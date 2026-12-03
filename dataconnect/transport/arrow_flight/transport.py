"""Arrow Flight implementation of the Transport interface.

This is the ONLY file in the SDK that imports ``pyarrow.flight``.
All pyarrow Flight exceptions are caught here and translated into
technology-agnostic ``TransportError`` subtypes before propagating up.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import platform
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from importlib.metadata import version

import pandas as pd
import pyarrow as pa
import pyarrow.flight as flight

from dataconnect.transport.arrow_flight.error_handler import extract_error_payload, parse_dataconnect_error
from dataconnect.transport.base import Transport
from dataconnect.transport.errors import TransportValidationError
from dataconnect.transport.models import (
    DataRef,
    DatasetTicket,
    DataTable,
    DatetimeFormatsRequest,
    DryPublishResponse,
    PublishRequest,
    PublishResponse,
    ResourceInfo,
    ResourceQuery,
)


def _to_resource_info(info: flight.FlightInfo) -> ResourceInfo:
    """Convert a pyarrow ``FlightInfo`` to a technology-agnostic ``ResourceInfo``."""

    descriptor_bytes = info.descriptor.command if info.descriptor else b""
    endpoints = [DataRef(ticket=e.ticket.ticket) for e in info.endpoints]
    schema_bytes = info.schema.serialize().to_pybytes()

    return ResourceInfo(
        descriptor=descriptor_bytes,
        endpoints=endpoints,
        schema_bytes=schema_bytes,
        total_records=info.total_records,
    )


def _to_bytes(table: pa.Table) -> DataTable:
    """Serialize a ``pa.Table`` to a technology-agnostic ``DataTable``.

    Each record batch is serialized individually as Arrow IPC bytes.
    The schema is serialized separately so it can be recovered without
    the data batches.
    """
    schema_bytes = table.schema.serialize().to_pybytes()

    sink = pa.BufferOutputStream()
    writer = pa.ipc.new_stream(sink, table.schema)
    for batch in table.to_batches():
        writer.write_batch(batch)
    writer.close()
    ipc_bytes = sink.getvalue().to_pybytes()

    return DataTable(schema_bytes=schema_bytes, ipc_bytes=ipc_bytes)


def _normalize_arrow_type(dtype: pa.DataType) -> pa.DataType:
    """Recursively normalize Arrow types that widen during a pandas round-trip.

    ``pa.Table.from_pandas()`` always infers the "large" variants because pandas
    has no distinction between them:

    * ``large_string``  → ``string``
    * ``large_binary``  → ``binary``
    * ``large_list<T>`` → ``list<T>``  (applied recursively to nested value types)

    Nested container types are normalized recursively so that widened types
    inside ``list``/``struct``/``map``/``fixed_size_list`` are also converted.
    """
    if dtype == pa.large_utf8():
        return pa.utf8()
    if dtype == pa.large_binary():
        return pa.binary()
    if pa.types.is_list(dtype):
        return pa.list_(_normalize_arrow_type(dtype.value_type))
    if pa.types.is_large_list(dtype):
        return pa.list_(_normalize_arrow_type(dtype.value_type))
    if pa.types.is_fixed_size_list(dtype):
        return pa.list_(_normalize_arrow_type(dtype.value_type), dtype.list_size)
    if pa.types.is_struct(dtype):
        normalized_fields = [field.with_type(_normalize_arrow_type(field.type)) for field in dtype]
        return pa.struct(normalized_fields)
    if pa.types.is_map(dtype):
        return pa.map_(
            _normalize_arrow_type(dtype.key_type),
            _normalize_arrow_type(dtype.item_type),
            keys_sorted=dtype.keys_sorted,
        )
    return dtype


_PANDAS_INTEGER_DTYPE_TO_ARROW: dict[str, pa.DataType] = {
    "int8": pa.int8(),
    "int16": pa.int16(),
    "int32": pa.int32(),
    "int64": pa.int64(),
    "Int8": pa.int8(),
    "Int16": pa.int16(),
    "Int32": pa.int32(),
    "Int64": pa.int64(),
    "uint8": pa.uint8(),
    "uint16": pa.uint16(),
    "uint32": pa.uint32(),
    "uint64": pa.uint64(),
    "UInt8": pa.uint8(),
    "UInt16": pa.uint16(),
    "UInt32": pa.uint32(),
    "UInt64": pa.uint64(),
}


def _arrow_type_for_publish_series(series: pd.Series) -> pa.DataType:
    """Infer an Arrow type for publish conversion with stable integer handling.

    Integer dtypes are taken from pandas dtype metadata to avoid version-dependent
    Arrow inference drift for empty/all-null columns.
    """
    mapped_integer_type = _PANDAS_INTEGER_DTYPE_TO_ARROW.get(str(series.dtype))
    if mapped_integer_type is not None:
        return mapped_integer_type

    return pa.array(series, from_pandas=True).type


def _table_from_pandas_for_publish(dataframe: pd.DataFrame) -> pa.Table:
    """Build a publish table using an explicit schema derived from pandas dtypes."""
    schema = pa.schema(
        [pa.field(column, _arrow_type_for_publish_series(dataframe[column])) for column in dataframe.columns]
    )
    return pa.Table.from_pandas(dataframe, schema=schema, preserve_index=False)


def _normalize_publish_table(df: pd.DataFrame, table: pa.Table) -> pa.Table:
    """Normalize publish table schema with dtype-driven integer-width behavior.

    Policy:
    * Preserve Arrow-backed widths (``pd.ArrowDtype`` columns).
    * Convert pandas default ``int64`` / ``Int64`` columns to ``int32``.
    * Rely on safe Arrow casting so values outside int32 bounds fail loudly.
    """
    changed = False
    normalized_fields: list[pa.Field] = []

    for field in table.schema:
        normalized_type = _normalize_arrow_type(field.type)
        series_dtype = df[field.name].dtype

        user_chose_width = isinstance(series_dtype, pd.ArrowDtype)
        uses_default_pandas_int64 = str(series_dtype) in {"int64", "Int64"}

        if pa.types.is_int64(normalized_type) and uses_default_pandas_int64 and not user_chose_width:
            normalized_type = pa.int32()

        if normalized_type != field.type:
            changed = True

        normalized_fields.append(field.with_type(normalized_type))

    if not changed:
        return table

    try:
        return table.cast(pa.schema(normalized_fields), safe=True)
    except pa.ArrowException as ex:
        raise TransportValidationError(
            error_code="VAL_001",
            message=(
                "Unable to normalize publish integer columns to int32. "
                "Ensure int64 values fit within int32 range or use an explicit Arrow-backed integer dtype."
            ),
            timestamp=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        ) from ex


_TRACE_ID_RESPONSE_HEADER = "x-dataconnect-trace-id"


class _TraceClientMiddleware(flight.ClientMiddleware):
    def __init__(
        self,
        capture_trace_id: Callable[[str | None], None],
        capture_payload_trace_id: Callable[[object], None],
    ) -> None:
        self._capture_trace_id = capture_trace_id
        self._capture_payload_trace_id = capture_payload_trace_id

    def received_headers(self, headers: dict[str, list[str | bytes]]) -> None:
        values = headers.get(_TRACE_ID_RESPONSE_HEADER)
        if not values:
            return

        trace_id = values[0]
        if isinstance(trace_id, bytes):
            try:
                trace_id = trace_id.decode("utf-8")
            except UnicodeDecodeError:
                return
        if trace_id:
            self._capture_trace_id(trace_id)

    def call_completed(self, exception: Exception | None) -> None:
        if exception is None:
            return

        payload = extract_error_payload(str(exception))
        if payload is not None:
            self._capture_payload_trace_id(payload.get("trace_id"))


class _TraceClientMiddlewareFactory(flight.ClientMiddlewareFactory):
    def __init__(
        self,
        begin_call: Callable[[], None],
        capture_trace_id: Callable[[str | None], None],
        capture_payload_trace_id: Callable[[object], None],
    ) -> None:
        self._begin_call = begin_call
        self._capture_trace_id = capture_trace_id
        self._capture_payload_trace_id = capture_payload_trace_id

    def start_call(self, _info: object) -> _TraceClientMiddleware:
        self._begin_call()
        return _TraceClientMiddleware(self._capture_trace_id, self._capture_payload_trace_id)


# Maps service-layer action names to the flight_type value the Arrow Flight server expects.
_ACTION_FLIGHT_TYPE: dict[str, str] = {
    "studies.list": "STUDIES",
    "datasets.list": "DATASETS",
    "dataset_versions.list": "VERSIONS",
    "data.fetch_ticket": "DATA_FETCH_TICKET",
}


class ArrowFlightTransport(Transport):
    """Flight transport implementation using pyarrow (default implementation)."""

    def __init__(
        self,
        host: str,
        port: int,
        use_tls: bool,
        token: str = "",
        user_uuid: str = "",
    ) -> None:
        """Create a new Arrow Flight transport.

        Args:
            host: Hostname or IP address of the Arrow Flight server.
            port: Port number to connect to.
            use_tls: Whether to use TLS (``grpc+tls``) for the connection.
            token: Optional Bearer token appended to every request header.
        """
        self._call_headers: list[tuple[bytes, bytes]] = []
        self._trace_id: str | None = None
        self._trace_middleware = _TraceClientMiddlewareFactory(
            self._begin_call, self._capture_trace_id, self._capture_payload_trace_id
        )

        scheme = "grpc+tls" if use_tls else "grpc"
        uri = f"{scheme}://{host}:{port}"

        try:
            self._client = self._get_client(uri, use_tls)
        except Exception as exc:
            raise parse_dataconnect_error(exc, trace_id=self._trace_id) from exc

        try:
            sdk_version = version("dataconnect-library-python")
        except Exception:
            sdk_version = "0.1.0"
        client_info_value = f"Python_SDK;{sdk_version};"
        self._call_headers.append((b"x-client-dataconnect", client_info_value.encode("utf-8")))

        if token:
            self._call_headers.append((b"authorization", f"Bearer {token}".encode()))

    def _get_client(self, uri: str, use_tls: bool) -> flight.FlightClient:
        """Construct a :class:`flight.FlightClient` for the given URI.

        On Windows with TLS enabled, system root certificates are read from
        the Windows certificate store (``Cert:\\LocalMachine\\Root``) via
        PowerShell and passed as ``tls_root_certs`` to work around pyarrow's
        lack of native Windows certificate store support.
        """
        is_windows = platform.system() == "Windows"

        if use_tls and is_windows:
            result = subprocess.run(
                [
                    "powershell.exe",
                    "-Command",
                    (
                        "Get-ChildItem -Path Cert:\\LocalMachine\\Root | "
                        "ForEach-Object { [System.Convert]::ToBase64String($_.RawData) }"
                    ),
                ],
                capture_output=True,
                text=True,
                check=True,
            )

            pem_parts = []
            for b64 in result.stdout.splitlines():
                b64 = b64.strip()
                if not b64:
                    continue
                base64.b64decode(b64, validate=True)
                lines = ["-----BEGIN CERTIFICATE-----"]
                lines += [b64[i : i + 64] for i in range(0, len(b64), 64)]
                lines.append("-----END CERTIFICATE-----")
                pem_parts.append("\n".join(lines))

            pem_certs = "\n".join(pem_parts).encode("utf-8")
            client = flight.FlightClient(uri, tls_root_certs=pem_certs, middleware=[self._trace_middleware])
        else:
            client = flight.FlightClient(uri, middleware=[self._trace_middleware])

        return client

    def _options(self) -> flight.FlightCallOptions:
        """Return call options containing the configured request headers."""
        return flight.FlightCallOptions(headers=self._call_headers)

    @property
    def trace_id(self) -> str | None:
        return self._trace_id

    def _begin_call(self) -> None:
        self._trace_id = None

    def begin_request(self) -> None:
        self._begin_call()

    def _capture_trace_id(self, trace_id: str | None) -> None:
        if trace_id:
            self._trace_id = trace_id

    def _capture_payload_trace_id(self, trace_id: object) -> None:
        if self._trace_id is None and isinstance(trace_id, str) and trace_id:
            self._trace_id = trace_id

    # Transport

    def list_resources(self, request: ResourceQuery) -> list[ResourceInfo]:
        """Translate the action name to Arrow Flight criteria and return resource records."""

        self._begin_call()
        flight_type = _ACTION_FLIGHT_TYPE.get(request.action)

        if flight_type is None:
            raise TransportValidationError(
                error_code="VAL_001",
                message=f"Unsupported action: {request.action}",
                timestamp=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            )

        body = json.loads(request.body) if request.body else {}
        criteria = json.dumps({**body, "flight_type": flight_type}, separators=(",", ":")).encode("utf-8")

        try:
            raw_flights = []
            for flight_info in self._client.list_flights(criteria, self._options()):
                if self._trace_id is None and flight_info.app_metadata:
                    try:
                        metadata = json.loads(flight_info.app_metadata.decode("utf-8"))
                        if isinstance(metadata, dict):
                            self._capture_payload_trace_id(metadata.get("trace_id"))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        pass
                raw_flights.append(flight_info)

            return [_to_resource_info(f) for f in raw_flights]

        except Exception as ex:
            raise parse_dataconnect_error(ex, trace_id=self._trace_id) from ex

    def get_ticket(self, ticket: DatasetTicket) -> DataTable:
        """Call FlightClient.do_get and read all chunks into a single pa.Table."""

        ticket_bytes = json.dumps(dataclasses.asdict(ticket), separators=(",", ":")).encode("utf-8")
        ticket = flight.Ticket(ticket_bytes)

        self._begin_call()
        try:
            table = self._client.do_get(ticket, self._options())

            if table.schema.metadata:
                raw_trace_id = table.schema.metadata.get(b"trace_id")
                if raw_trace_id is not None:
                    try:
                        trace_id = raw_trace_id.decode("utf-8")
                    except UnicodeDecodeError:
                        pass
                    else:
                        self._capture_payload_trace_id(trace_id)

            batches: list[pa.RecordBatch] = []
            while True:
                try:
                    chunk, _metadata = table.read_chunk()
                    batches.append(chunk)
                except StopIteration:
                    break
                except flight.FlightError as ex:
                    raise parse_dataconnect_error(ex, trace_id=self._trace_id) from ex

            return _to_bytes(pa.Table.from_batches(batches, schema=table.schema))

        except Exception as ex:
            raise parse_dataconnect_error(ex, trace_id=self._trace_id) from ex

    def dry_publish_dataset(self, publish_request: PublishRequest) -> DryPublishResponse:
        """Send a dataset to the server via Arrow Flight ``do_put`` and return the validation result.

        The method serialises the request DataFrame to Arrow IPC, streams it to
        the server batch-by-batch, then reads two metadata responses from the
        server before closing the call:

        1. A JSON buffer containing validation fields (status, error lists, …).
        2. An optional Arrow IPC buffer containing the invalid-records table
           (``None`` when all rows pass validation).

        The ``done_writing()`` / ``close()`` split is intentional:
        * ``done_writing()`` signals end-of-stream without closing the RPC call,
          allowing the metadata reads to complete while the call is still alive.
        * ``writer.close()`` in the ``finally`` block always terminates the call,
          even if writing or reading raises.

        Args:
            request: A :class:`PublishRequest` carrying the encoded server config
                (``input_config``) and the dataset as a ``pd.DataFrame``.

        Returns:
            A :class:`DryPublishResponse` populated from the server's JSON response and,
            when present, the invalid-records Arrow table converted to a
            ``pd.DataFrame``.

        Raises:
            TransportError: Any Arrow Flight or gRPC error is translated by
                :func:`parse_dataconnect_error` before propagating.
        """

        self._begin_call()
        descriptor_bytes = publish_request.input_config.encode("utf-8")
        flight_descriptor = flight.FlightDescriptor.for_path(descriptor_bytes)

        arrow_table = _normalize_publish_table(
            publish_request.data,
            _table_from_pandas_for_publish(publish_request.data),
        )

        try:
            writer, reader = self._client.do_put(flight_descriptor, arrow_table.schema, self._options())

            try:
                for batch in arrow_table.to_batches():
                    writer.write_batch(batch)
                writer.done_writing()  # only signal completion when all batches succeeded

                # Read while the RPC call is still open (before writer.close())
                # The server first writes a JSON result, then the Arrow table as IPC bytes
                _json_buf = reader.read()
                json_result = json.loads(_json_buf.to_pybytes())
                self._capture_payload_trace_id(json_result.get("trace_id"))

                # Read the Arrow table returned by the server upon successful publishing
                metadata_buf = reader.read()
                result_table = pa.ipc.open_stream(pa.BufferReader(metadata_buf)).read_all() if metadata_buf else None
            finally:
                writer.close()  # terminates the RPC call — must happen after all reads

            return DryPublishResponse.from_json(
                json_result,
                invalid_records=result_table.to_pandas() if result_table else None,
            )

        except Exception as ex:
            raise parse_dataconnect_error(ex, trace_id=self._trace_id) from ex

    def publish_dataset(self, publish_request: PublishRequest) -> PublishResponse:
        """Send a dataset to the server via Arrow Flight ``do_put`` and return the publish result.

        Follows the same two-phase metadata protocol as :meth:`dry_publish_dataset`:
        the server first returns a JSON result buffer, then an optional Arrow IPC
        buffer containing any invalid records.

        Args:
            publish_request: A :class:`PublishRequest` carrying the encoded server
                config (``input_config``) and the dataset as a ``pd.DataFrame``.

        Returns:
            A :class:`PublishResponse` populated from the server's JSON response,
            including the assigned dataset UUID, version, and record counts.

        Raises:
            TransportError: Any Arrow Flight or gRPC error is translated by
                :func:`parse_dataconnect_error` before propagating.
        """
        self._begin_call()
        descriptor_bytes = publish_request.input_config.encode("utf-8")
        flight_descriptor = flight.FlightDescriptor.for_path(descriptor_bytes)

        arrow_table = _normalize_publish_table(
            publish_request.data,
            _table_from_pandas_for_publish(publish_request.data),
        )

        try:
            writer, reader = self._client.do_put(flight_descriptor, arrow_table.schema, self._options())

            try:
                for batch in arrow_table.to_batches():
                    writer.write_batch(batch)
                writer.done_writing()  # only signal completion when all batches succeeded

                # Read while the RPC call is still open (before writer.close())
                # The server first writes a JSON result, then the Arrow table as IPC bytes
                _json_buf = reader.read()
                json_result = json.loads(_json_buf.to_pybytes())
                self._capture_payload_trace_id(json_result.get("trace_id"))

                # Read the Arrow table returned by the server upon successful publishing
                metadata_buf = reader.read()
                result_table = pa.ipc.open_stream(pa.BufferReader(metadata_buf)).read_all() if metadata_buf else None
            finally:
                writer.close()  # terminates the RPC call — must happen after all reads

            return PublishResponse.from_json(
                json_result,
                invalid_records=result_table.to_pandas() if result_table else None,
            )

        except Exception as ex:
            raise parse_dataconnect_error(ex, trace_id=self._trace_id) from ex

    def get_datetime_formats(self, request: DatetimeFormatsRequest) -> list[str]:
        """Invoke the Arrow Flight ``get_datetime_formats`` action and return the format list.

        The server expects a JSON body of the form
        ``{"project_token": "...", "type": "all|date|datetime"}`` and responds
        with a single :class:`flight.Result` whose body is a JSON-encoded list
        of format strings already filtered server-side.

        Args:
            request: A :class:`DatetimeFormatsRequest` carrying the project
                token and the ``format_type`` filter for server validation.

        Returns:
            A list of supported format strings.  Returns an empty list if the
            server produced no results.

        Raises:
            TransportError: Any Arrow Flight or gRPC error is translated by
                :func:`parse_dataconnect_error` before propagating.
        """
        payload = {"project_token": request.project_token, "type": request.format_type}
        action = flight.Action("get_datetime_formats", json.dumps(payload).encode("utf-8"))

        self._begin_call()
        try:
            response: object = None
            received = False
            for result in self._client.do_action(action, self._options()):
                if received:
                    continue
                received = True
                response = json.loads(result.body.to_pybytes().decode("utf-8"))
                # Capture before the stream is drained so a late failure keeps the ID.
                if isinstance(response, dict):
                    self._capture_payload_trace_id(response.get("trace_id"))

            if isinstance(response, list):
                return response
            if isinstance(response, dict):
                return response.get("formats", [])
            return []

        except Exception as ex:
            raise parse_dataconnect_error(ex, trace_id=self._trace_id) from ex

    def close(self) -> None:
        self._client.close()
