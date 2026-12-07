"""Unit tests for the publish feature.

Covers:
- ``publish_response_to_domain``              (service mapper)
- ``DefaultDataConnectService.publish``       (service layer)
- ``ArrowFlightTransport.publish_dataset``    (transport layer)
- ``DataConnectClient.dry_publish``           (client façade)
- ``DataConnectClient.publish``               (client façade)
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from unittest.mock import MagicMock, patch
from uuid import UUID

import pandas as pd
import pyarrow as pa
import pytest

from dataconnect.client import DataConnectClient
from dataconnect.exceptions import ValidationError
from dataconnect.models import DryPublishResult, PublishResult, ResultMetadata
from dataconnect.service.default import DefaultDataConnectService
from dataconnect.service.mappers import publish_response_to_domain, resource_to_fetched_data
from dataconnect.transport.arrow_flight.transport import ArrowFlightTransport, _to_publish_table
from dataconnect.transport.base import Transport
from dataconnect.transport.errors import TransportValidationError
from dataconnect.transport.models import (
    DatasetTicket,
    DataTable,
    DatetimeFormatsRequest,
    DryPublishResponse,
    PublishRequest,
    PublishResponse,
    ResourceInfo,
    ResourceQuery,
    ResponseMetadata,
    ResponseMetrics,
)

# ---------------------------------------------------------------------------
# Helpers shared across test suites
# ---------------------------------------------------------------------------


def _make_publish_response(**overrides: object) -> PublishResponse:
    """Return a fully-populated ``PublishResponse``; overrides use the flat legacy names."""
    flat: dict = {
        "status": True,
        "dataset_name": "demo_dataset",
        "dataset_uuid": "0158ea12-4004-3817-899b-2de6becbc0f9",
        "dataset_version": 1,
        "dataset_batch_number": 1,
        "valid_record_count": 10,
        "duplicate_record_count": 0,
        "invalid_record_count": 0,
        "invalid_records": None,
        **overrides,
    }
    return PublishResponse(
        success=flat["status"],
        metadata=ResponseMetadata(
            dataset_name=flat["dataset_name"],
            dataset_version=flat["dataset_version"],
            dataset_uuid=flat["dataset_uuid"],
            dataset_batch_number=flat["dataset_batch_number"],
        ),
        metrics=ResponseMetrics(
            total_valid_rows=flat["valid_record_count"],
            total_invalid_rows=flat["invalid_record_count"],
            total_duplicate_rows=flat["duplicate_record_count"],
        ),
        invalid_records=flat["invalid_records"],
    )


def _make_json_buf(d: dict) -> pa.Buffer:
    return pa.py_buffer(json.dumps(d).encode("utf-8"))


def _make_ipc_buf(df: pd.DataFrame) -> pa.Buffer:
    table = pa.Table.from_pandas(df)
    sink = pa.BufferOutputStream()
    w = pa.ipc.new_stream(sink, table.schema)
    w.write_table(table)
    w.close()
    return pa.py_buffer(sink.getvalue().to_pybytes())


# ---------------------------------------------------------------------------
# publish_response_to_domain
# ---------------------------------------------------------------------------


class TestPublishResponseToDomain:
    """Every field of ``PublishResponse`` must land on the correct attribute of
    ``PublishResult``."""

    def test_status_true_is_mapped(self) -> None:
        assert publish_response_to_domain(_make_publish_response(status=True)).status is True

    def test_status_false_is_mapped(self) -> None:
        assert publish_response_to_domain(_make_publish_response(status=False)).status is False

    def test_dataset_name_mapped(self) -> None:
        result = publish_response_to_domain(_make_publish_response(dataset_name="my_ds"))
        assert result.dataset_name == "my_ds"

    def test_dataset_uuid_mapped(self) -> None:
        uid = "0158ea12-4004-3817-899b-2de6becbc0f9"
        result = publish_response_to_domain(_make_publish_response(dataset_uuid=uid))
        assert result.dataset_uuid == uid

    def test_dataset_version_mapped(self) -> None:
        result = publish_response_to_domain(_make_publish_response(dataset_version=3))
        assert result.dataset_version == 3

    def test_valid_record_count_mapped(self) -> None:
        result = publish_response_to_domain(_make_publish_response(valid_record_count=50))
        assert result.valid_record_count == 50

    def test_duplicate_record_count_mapped(self) -> None:
        result = publish_response_to_domain(_make_publish_response(duplicate_record_count=5))
        assert result.duplicate_record_count == 5

    def test_invalid_record_count_mapped(self) -> None:
        result = publish_response_to_domain(_make_publish_response(invalid_record_count=2))
        assert result.invalid_record_count == 2

    def test_invalid_records_none_preserved(self) -> None:
        result = publish_response_to_domain(_make_publish_response(invalid_records=None))
        assert result.invalid_records is None

    def test_invalid_records_dataframe_preserved(self) -> None:
        df = pd.DataFrame({"col": [1, 2, 3]})
        result = publish_response_to_domain(_make_publish_response(invalid_records=df))
        assert result.invalid_records is df

    def test_none_result_returns_status_false(self) -> None:
        result = publish_response_to_domain(None)
        assert isinstance(result, PublishResult)
        assert result.status is False

    def test_returns_publish_result_instance(self) -> None:
        result = publish_response_to_domain(_make_publish_response())
        assert isinstance(result, PublishResult)

    def test_trace_id_is_not_added_to_result_contract(self) -> None:
        result = publish_response_to_domain(_make_publish_response())
        assert not hasattr(result, "trace_id")


# ---------------------------------------------------------------------------
# DefaultDataConnectService.publish
# ---------------------------------------------------------------------------


class _StubTransport(Transport):
    """Minimal stub that satisfies the Transport ABC for publish tests."""

    def __init__(
        self,
        publish_return: PublishResponse | None = None,
        raise_error: Exception | None = None,
    ) -> None:
        self._return = publish_return
        self._raise = raise_error
        self.last_request: PublishRequest | None = None

    def list_resources(self, request: ResourceQuery) -> list[ResourceInfo]:
        return []

    def get_ticket(self, ticket: DatasetTicket) -> DataTable:
        raise NotImplementedError

    def dry_publish_dataset(self, publish_request: PublishRequest) -> DryPublishResponse:
        raise NotImplementedError

    def publish_dataset(self, publish_request: PublishRequest) -> PublishResponse:
        self.last_request = publish_request
        if self._raise is not None:
            raise self._raise
        return self._return  # type: ignore[return-value]

    def get_datetime_formats(self, request: DatetimeFormatsRequest) -> list[str]:
        raise NotImplementedError

    def close(self) -> None:
        pass


def _make_service(
    publish_return: PublishResponse | None = None,
    raise_error: Exception | None = None,
) -> tuple[DefaultDataConnectService, _StubTransport]:
    transport = _StubTransport(publish_return=publish_return, raise_error=raise_error)
    return DefaultDataConnectService(transport), transport


def _default_publish_args() -> dict:
    return dict(
        project_token="tok_abc123",
        dataset_name="my_dataset",
        key_columns=["site_id"],
        source_datasets=[UUID("0158ea12-4004-3817-899b-2de6becbc0f9")],
        data=pd.DataFrame({"site_id": ["S1"], "value": [1]}),
    )


class TestPublishService:
    """``DefaultDataConnectService.publish`` must build the correct request,
    delegate to the transport, map the response, and translate errors."""

    def test_returns_publish_result_instance(self) -> None:
        service, _ = _make_service(publish_return=_make_publish_response())
        result = service.publish(**_default_publish_args())
        assert isinstance(result, PublishResult)

    def test_successful_status_is_propagated(self) -> None:
        service, _ = _make_service(publish_return=_make_publish_response(status=True))
        assert service.publish(**_default_publish_args()).status is True

    # --- input_config JSON content ---

    def test_input_config_sets_is_dry_publish_false(self) -> None:
        service, transport = _make_service(publish_return=_make_publish_response())
        service.publish(**_default_publish_args())
        assert transport.last_request is not None
        config = json.loads(transport.last_request.input_config)
        assert config["is_dry_publish"] is False

    def test_input_config_contains_project_token(self) -> None:
        service, transport = _make_service(publish_return=_make_publish_response())
        service.publish(**_default_publish_args())
        assert transport.last_request is not None
        assert json.loads(transport.last_request.input_config)["project_token"] == "tok_abc123"

    def test_input_config_contains_dataset_name(self) -> None:
        service, transport = _make_service(publish_return=_make_publish_response())
        service.publish(**_default_publish_args())
        assert transport.last_request is not None
        assert json.loads(transport.last_request.input_config)["dataset_name"] == "my_dataset"

    def test_input_config_contains_key_columns(self) -> None:
        service, transport = _make_service(publish_return=_make_publish_response())
        service.publish(**_default_publish_args())
        assert transport.last_request is not None
        assert json.loads(transport.last_request.input_config)["key_columns"] == ["site_id"]

    def test_input_config_source_datasets_serialized_as_strings(self) -> None:
        service, transport = _make_service(publish_return=_make_publish_response())
        service.publish(**_default_publish_args())
        assert transport.last_request is not None
        config = json.loads(transport.last_request.input_config)
        assert config["source_datasets"] == ["0158ea12-4004-3817-899b-2de6becbc0f9"]

    def test_datetime_formats_defaults_to_empty_dict(self) -> None:
        service, transport = _make_service(publish_return=_make_publish_response())
        service.publish(**_default_publish_args())  # no datetime_formats kwarg
        assert transport.last_request is not None
        assert json.loads(transport.last_request.input_config)["datetime_formats"] == {}

    def test_datetime_formats_passed_through_when_provided(self) -> None:
        service, transport = _make_service(publish_return=_make_publish_response())
        args = _default_publish_args()
        args["datetime_formats"] = {"visit_date": "yyyy-MM-dd"}
        service.publish(**args)
        assert transport.last_request is not None
        assert json.loads(transport.last_request.input_config)["datetime_formats"] == {"visit_date": "yyyy-MM-dd"}

    def test_data_dataframe_passed_to_transport(self) -> None:
        service, transport = _make_service(publish_return=_make_publish_response())
        df = pd.DataFrame({"a": [1, 2, 3]})
        args = _default_publish_args()
        args["data"] = df
        service.publish(**args)
        assert transport.last_request is not None
        assert transport.last_request.data is df

    # --- falsy / None result ---

    def test_none_transport_result_returns_status_false(self) -> None:
        service, _ = _make_service(publish_return=None)
        result = service.publish(**_default_publish_args())
        assert isinstance(result, PublishResult)
        assert result.status is False

    # --- error translation ---

    def test_transport_validation_error_is_translated_to_service_error(self) -> None:
        err = TransportValidationError(
            error_code="VAL_001",
            message="schema mismatch",
            timestamp="2024-01-01T00:00:00Z",
        )
        service, _ = _make_service(raise_error=err)
        with pytest.raises(ValidationError):
            service.publish(**_default_publish_args())


# ---------------------------------------------------------------------------
# _to_publish_table
# ---------------------------------------------------------------------------


def _ipc_data_table(table: pa.Table) -> DataTable:
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    return DataTable(schema_bytes=table.schema.serialize().to_pybytes(), ipc_bytes=sink.getvalue().to_pybytes())


def _integer_dtype_cases() -> Iterator[object]:
    """Every pandas integer dtype family x width x signedness, with the Arrow type it is published as."""
    for signed in (True, False):
        for bits in (8, 16, 32, 64):
            arrow_type = getattr(pa, f"{'' if signed else 'u'}int{bits}")()
            numpy_dtype = f"{'' if signed else 'u'}int{bits}"
            nullable_dtype = f"{'' if signed else 'U'}Int{bits}"
            # Only numpy int64 is narrowed: it is what pandas infers for plain Python ints.
            numpy_expected = pa.int32() if numpy_dtype == "int64" else arrow_type
            yield pytest.param(numpy_dtype, numpy_expected, id=f"numpy-{numpy_dtype}")
            yield pytest.param(nullable_dtype, arrow_type, id=f"nullable-{nullable_dtype}")
            yield pytest.param(pd.ArrowDtype(arrow_type), arrow_type, id=f"{numpy_dtype}[pyarrow]")


class TestToPublishTable:
    """pandas' inferred int64 columns are published as Int (int32) when their
    values fit and as Long otherwise; explicitly chosen dtypes keep their width."""

    @pytest.mark.parametrize(
        "series",
        [
            pd.Series([1, 2, 3]),
            pd.Series([1, 2, 3], dtype=object),
            pd.Series([], dtype="int64"),
        ],
        ids=["inferred-int64", "object-ints", "empty-int64"],
    )
    def test_default_int64_becomes_int32_preserving_values(self, series: pd.Series) -> None:
        table = _to_publish_table(pd.DataFrame({"c": series}))

        assert table.schema.field("c").type == pa.int32()
        assert table.column("c").to_pylist() == [int(v) for v in series]

    def test_int32_bounds_are_accepted(self) -> None:
        table = _to_publish_table(pd.DataFrame({"c": [2**31 - 1, -(2**31)]}))

        assert table.column("c").to_pylist() == [2**31 - 1, -(2**31)]

    @pytest.mark.parametrize(
        "series",
        [
            pd.Series([1, 2**31]),
            pd.Series([-(2**31) - 1, 1]),
            pd.Series([2**40], dtype=object),
        ],
        ids=["above-int32", "below-int32", "object-ints"],
    )
    def test_inferred_int64_outside_int32_is_published_as_long(self, series: pd.Series) -> None:
        table = _to_publish_table(pd.DataFrame({"c": series}))

        assert table.schema.field("c").type == pa.int64()
        assert table.column("c").to_pylist() == list(series)

    def test_each_integer_column_is_sized_independently(self) -> None:
        big = 292193912391233
        df = pd.DataFrame(
            {
                "inferred_int": [23, 33],
                "explicit_Int64_small": pd.Series([23, 41], dtype="Int64"),
                "explicit_Int64_big": pd.Series([big, big], dtype="Int64"),
                "inferred_big": [big, big],
            }
        )

        table = _to_publish_table(df)

        assert [f.type for f in table.schema] == [pa.int32(), pa.int64(), pa.int64(), pa.int64()]
        assert table.column("inferred_big").to_pylist() == [big, big]

    @pytest.mark.parametrize(("dtype", "expected"), list(_integer_dtype_cases()))
    def test_integer_dtype_width_matrix(self, dtype: object, expected: pa.DataType) -> None:
        series = pd.Series([0, 1], dtype=dtype)
        table = _to_publish_table(pd.DataFrame({"c": series}))

        assert table.schema.field("c").type == expected
        assert table.column("c").to_pylist() == [0, 1]

    @pytest.mark.parametrize(
        "dtype",
        [pd.ArrowDtype(pa.int64()), "Int64"],
        ids=["int64[pyarrow]", "nullable-Int64"],
    )
    def test_explicit_int64_allows_long_values(self, dtype: object) -> None:
        table = _to_publish_table(pd.DataFrame({"c": pd.Series([2**40, None], dtype=dtype)}))

        assert table.schema.field("c").type == pa.int64()
        assert table.column("c").to_pylist() == [2**40, None]

    def test_non_string_column_names_are_supported(self) -> None:
        table = _to_publish_table(pd.DataFrame({0: [1], 1: ["a"]}))

        assert table.schema == pa.schema([pa.field("0", pa.int32()), pa.field("1", pa.utf8())])

    def test_fetched_int_and_long_columns_round_trip_unchanged(self) -> None:
        source = pa.table({"int_col": pa.array([1, None], pa.int32()), "long_col": pa.array([1, 2**40], pa.int64())})
        fetched = resource_to_fetched_data(_ipc_data_table(source))

        table = _to_publish_table(fetched)

        assert table.schema.field("int_col").type == pa.int32()
        assert table.schema.field("long_col").type == pa.int64()


# ---------------------------------------------------------------------------
# ArrowFlightTransport.publish_dataset
# ---------------------------------------------------------------------------


def _make_flight_transport() -> ArrowFlightTransport:
    """Create an ``ArrowFlightTransport`` with a mocked ``FlightClient``."""
    with patch.object(ArrowFlightTransport, "_get_client", return_value=MagicMock()):
        return ArrowFlightTransport(host="localhost", port=5005, use_tls=False)


def _wire_do_put(
    transport: ArrowFlightTransport,
    json_resp: dict,
    invalid_records_df: pd.DataFrame | None = None,
) -> tuple[MagicMock, MagicMock]:
    """Configure ``transport._client.do_put`` to return controlled writer/reader mocks."""
    json_buf = _make_json_buf(json_resp)
    ipc_buf = _make_ipc_buf(invalid_records_df) if invalid_records_df is not None else None

    reader_mock = MagicMock()
    reader_mock.read.side_effect = [json_buf, ipc_buf]
    writer_mock = MagicMock()
    transport._client.do_put.return_value = (writer_mock, reader_mock)
    return writer_mock, reader_mock


# A minimal valid envelope the server would return for a live publish call.
_VALID_JSON_RESP: dict = {
    "success": True,
    "metadata": {
        "dataset_name": "demo_dataset",
        "dataset_version": 1,
        "column_count": 1,
        "dataset_uuid": "0158ea12-4004-3817-899b-2de6becbc0f9",
        "dataset_batch_number": 1,
    },
    "metrics": {"total_valid_rows": 1, "total_invalid_rows": 0, "total_duplicate_rows": 0},
    "checks": {
        "schema_is_valid": True,
        "config_is_valid": True,
        "date_formats_are_valid": True,
        "dataset_is_valid": True,
        "invalid_datetime_formats": {},
    },
    "errors": [],
    "invalid_records": [],
}


class TestPublishDatasetTransport:
    """``ArrowFlightTransport.publish_dataset`` must normalise the Arrow schema,
    manage the writer lifecycle correctly, and build ``PublishResponse`` from
    the server's two-phase metadata response."""

    # --- schema normalisation ---

    def test_large_string_columns_cast_to_string_before_send(self) -> None:
        transport = _make_flight_transport()
        _wire_do_put(transport, _VALID_JSON_RESP)

        df = pd.DataFrame({"name": ["Alice", "Bob"], "age": [30, 25]})
        transport.publish_dataset(PublishRequest(input_config="{}", data=df))

        sent_schema = transport._client.do_put.call_args[0][1]
        assert sent_schema.field("name").type == pa.utf8(), "large_string should have been normalised to string"

    def test_default_int64_column_sent_as_int32_and_float_unchanged(self) -> None:
        transport = _make_flight_transport()
        _wire_do_put(transport, _VALID_JSON_RESP)

        df = pd.DataFrame({"count": [1, 2], "score": [1.1, 2.2]})
        transport.publish_dataset(PublishRequest(input_config="{}", data=df))

        sent_schema = transport._client.do_put.call_args[0][1]
        assert sent_schema.field("count").type == pa.int32()
        assert sent_schema.field("score").type == pa.float64()

    def test_int_overflow_column_sent_as_long(self) -> None:
        transport = _make_flight_transport()
        _wire_do_put(transport, _VALID_JSON_RESP)

        df = pd.DataFrame({"count": [1, 2**31]})
        transport.publish_dataset(PublishRequest(input_config="{}", data=df))

        sent_schema = transport._client.do_put.call_args[0][1]
        assert sent_schema.field("count").type == pa.int64()

    # --- writer lifecycle ---

    def test_done_writing_is_called_once_on_success(self) -> None:
        transport = _make_flight_transport()
        writer_mock, _ = _wire_do_put(transport, _VALID_JSON_RESP)

        transport.publish_dataset(PublishRequest(input_config="{}", data=pd.DataFrame({"x": [1]})))
        writer_mock.done_writing.assert_called_once()

    def test_close_is_called_once_on_success(self) -> None:
        transport = _make_flight_transport()
        writer_mock, _ = _wire_do_put(transport, _VALID_JSON_RESP)

        transport.publish_dataset(PublishRequest(input_config="{}", data=pd.DataFrame({"x": [1]})))
        writer_mock.close.assert_called_once()

    def test_done_writing_precedes_close(self) -> None:
        transport = _make_flight_transport()
        writer_mock, _ = _wire_do_put(transport, _VALID_JSON_RESP)

        transport.publish_dataset(PublishRequest(input_config="{}", data=pd.DataFrame({"x": [1]})))
        method_names = [str(c) for c in writer_mock.method_calls]
        done_idx = next(i for i, n in enumerate(method_names) if "done_writing" in n)
        close_idx = next(i for i, n in enumerate(method_names) if "close" in n)
        assert done_idx < close_idx, "done_writing() must be called before close()"

    def test_close_called_even_when_write_batch_raises(self) -> None:
        transport = _make_flight_transport()
        writer_mock = MagicMock()
        writer_mock.write_batch.side_effect = RuntimeError("network error")
        reader_mock = MagicMock()
        transport._client.do_put.return_value = (writer_mock, reader_mock)

        from dataconnect.transport.errors import TransportError

        with pytest.raises(TransportError):
            transport.publish_dataset(PublishRequest(input_config="{}", data=pd.DataFrame({"x": [1]})))

        writer_mock.close.assert_called_once()

    def test_done_writing_not_called_when_write_batch_raises(self) -> None:
        transport = _make_flight_transport()
        writer_mock = MagicMock()
        writer_mock.write_batch.side_effect = RuntimeError("network error")
        transport._client.do_put.return_value = (writer_mock, MagicMock())

        from dataconnect.transport.errors import TransportError

        with pytest.raises(TransportError):
            transport.publish_dataset(PublishRequest(input_config="{}", data=pd.DataFrame({"x": [1]})))

        writer_mock.done_writing.assert_not_called()

    # --- response parsing ---

    def test_returns_publish_response_instance(self) -> None:
        transport = _make_flight_transport()
        _wire_do_put(transport, _VALID_JSON_RESP)

        result = transport.publish_dataset(PublishRequest(input_config="{}", data=pd.DataFrame({"x": [1]})))
        assert isinstance(result, PublishResponse)

    def test_captures_trace_id_from_response_payload_without_changing_result(self) -> None:
        transport = _make_flight_transport()
        _wire_do_put(transport, {**_VALID_JSON_RESP, "trace_id": "publish-trace"})

        result = transport.publish_dataset(PublishRequest(input_config="{}", data=pd.DataFrame({"x": [1]})))

        assert transport.trace_id == "publish-trace"
        assert not hasattr(result, "trace_id")

    def test_status_parsed_from_json(self) -> None:
        transport = _make_flight_transport()
        _wire_do_put(transport, {**_VALID_JSON_RESP, "success": False})

        result = transport.publish_dataset(PublishRequest(input_config="{}", data=pd.DataFrame({"x": [1]})))
        assert result.success is False

    def test_dataset_uuid_parsed_from_json(self) -> None:
        transport = _make_flight_transport()
        uid = "aaaabbbb-1111-2222-3333-ccccddddeeee"
        _wire_do_put(transport, {**_VALID_JSON_RESP, "metadata": {**_VALID_JSON_RESP["metadata"], "dataset_uuid": uid}})

        result = transport.publish_dataset(PublishRequest(input_config="{}", data=pd.DataFrame({"x": [1]})))
        assert result.metadata.dataset_uuid == uid

    def test_dataset_version_parsed_from_json(self) -> None:
        transport = _make_flight_transport()
        metadata = {**_VALID_JSON_RESP["metadata"], "dataset_version": 7}
        _wire_do_put(transport, {**_VALID_JSON_RESP, "metadata": metadata})

        result = transport.publish_dataset(PublishRequest(input_config="{}", data=pd.DataFrame({"x": [1]})))
        assert result.metadata.dataset_version == 7

    def test_none_ipc_buf_yields_no_invalid_records(self) -> None:
        transport = _make_flight_transport()
        json_buf = _make_json_buf(_VALID_JSON_RESP)
        reader_mock = MagicMock()
        reader_mock.read.side_effect = [json_buf, None]
        writer_mock = MagicMock()
        transport._client.do_put.return_value = (writer_mock, reader_mock)

        result = transport.publish_dataset(PublishRequest(input_config="{}", data=pd.DataFrame({"x": [1]})))
        assert result.invalid_records is None

    def test_ipc_buf_is_decoded_to_dataframe(self) -> None:
        transport = _make_flight_transport()
        invalid_df = pd.DataFrame({"row_id": [10, 20], "reason": ["bad type", "null value"]})
        _wire_do_put(transport, _VALID_JSON_RESP, invalid_records_df=invalid_df)

        result = transport.publish_dataset(PublishRequest(input_config="{}", data=pd.DataFrame({"x": [1]})))
        assert result.invalid_records is not None
        assert list(result.invalid_records.columns) == ["row_id", "reason"]
        assert len(result.invalid_records) == 2


# ---------------------------------------------------------------------------
# DataConnectClient.dry_publish and DataConnectClient.publish (façade)
# ---------------------------------------------------------------------------


class _FakeService:
    """Minimal fake service to verify the client delegates correctly."""

    def __init__(
        self,
        dry_publish_return: DryPublishResult | None = None,
        publish_return: PublishResult | None = None,
    ) -> None:
        self._dry_publish_return = dry_publish_return or DryPublishResult(success=True)
        self._publish_return = publish_return or PublishResult(success=True)
        self.dry_publish_calls: list[dict] = []
        self.publish_calls: list[dict] = []

    def dry_publish(self, **kwargs: object) -> DryPublishResult:
        self.dry_publish_calls.append(kwargs)
        return self._dry_publish_return

    def publish(self, **kwargs: object) -> PublishResult:
        self.publish_calls.append(kwargs)
        return self._publish_return

    def get_studies(self, **kwargs: object) -> None:  # type: ignore[return]
        pass

    def get_datasets(self, **kwargs: object) -> None:  # type: ignore[return]
        pass

    def get_dataset_versions(self, **kwargs: object) -> None:  # type: ignore[return]
        pass

    def fetch_data(self, **kwargs: object) -> None:  # type: ignore[return]
        pass

    def close(self) -> None:
        pass


def _default_args() -> dict:
    return dict(
        project_token="tok_xyz",
        dataset_name="labs",
        key_columns=["subject_id"],
        source_datasets=[UUID("0158ea12-4004-3817-899b-2de6becbc0f9")],
        data=pd.DataFrame({"subject_id": ["S01"]}),
    )


class TestClientDryPublish:
    """``DataConnectClient.dry_publish`` must delegate all arguments to the service."""

    def test_returns_dry_publish_result(self) -> None:
        service = _FakeService(dry_publish_return=DryPublishResult(success=True))
        client = DataConnectClient(service)  # type: ignore[arg-type]
        result = client.dry_publish(**_default_args())
        assert isinstance(result, DryPublishResult)

    def test_delegates_all_args_to_service(self) -> None:
        service = _FakeService()
        client = DataConnectClient(service)  # type: ignore[arg-type]
        args = _default_args()
        args["datetime_formats"] = {"visit_date": "yyyy-MM-dd"}
        client.dry_publish(**args)

        assert len(service.dry_publish_calls) == 1
        call = service.dry_publish_calls[0]
        assert call["project_token"] == "tok_xyz"
        assert call["dataset_name"] == "labs"
        assert call["key_columns"] == ["subject_id"]
        assert call["datetime_formats"] == {"visit_date": "yyyy-MM-dd"}

    def test_datetime_formats_none_forwarded_as_none(self) -> None:
        service = _FakeService()
        client = DataConnectClient(service)  # type: ignore[arg-type]
        client.dry_publish(**_default_args())  # no datetime_formats kwarg
        call = service.dry_publish_calls[0]
        assert call["datetime_formats"] is None

    def test_result_from_service_is_returned_unchanged(self) -> None:
        expected = DryPublishResult(success=False, errors=["schema mismatch"])
        service = _FakeService(dry_publish_return=expected)
        client = DataConnectClient(service)  # type: ignore[arg-type]
        result = client.dry_publish(**_default_args())
        assert result is expected


class TestClientPublish:
    """``DataConnectClient.publish`` must delegate all arguments to the service."""

    def test_returns_publish_result(self) -> None:
        service = _FakeService(publish_return=PublishResult(success=True))
        client = DataConnectClient(service)  # type: ignore[arg-type]
        result = client.publish(**_default_args())
        assert isinstance(result, PublishResult)

    def test_delegates_all_args_to_service(self) -> None:
        service = _FakeService()
        client = DataConnectClient(service)  # type: ignore[arg-type]
        args = _default_args()
        args["datetime_formats"] = {"collected_dt": "yyyy-MM-dd"}
        client.publish(**args)

        assert len(service.publish_calls) == 1
        call = service.publish_calls[0]
        assert call["project_token"] == "tok_xyz"
        assert call["dataset_name"] == "labs"
        assert call["key_columns"] == ["subject_id"]
        assert call["datetime_formats"] == {"collected_dt": "yyyy-MM-dd"}

    def test_datetime_formats_none_forwarded_as_none(self) -> None:
        service = _FakeService()
        client = DataConnectClient(service)  # type: ignore[arg-type]
        client.publish(**_default_args())  # no datetime_formats kwarg
        call = service.publish_calls[0]
        assert call["datetime_formats"] is None

    def test_result_from_service_is_returned_unchanged(self) -> None:
        expected = PublishResult(success=True, metadata=ResultMetadata(dataset_uuid="abc-123", dataset_version=2))
        service = _FakeService(publish_return=expected)
        client = DataConnectClient(service)  # type: ignore[arg-type]
        result = client.publish(**_default_args())
        assert result is expected
