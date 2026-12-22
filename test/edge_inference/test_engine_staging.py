"""TensorRT engines in the model repository: should_update, atomic staging, and the model updater's per-cycle flow."""

import hashlib
import os
import tempfile
from pathlib import Path
from unittest import mock

import pytest

from app.core import tensorrt_engines as te
from app.core.edge_inference import (
    EdgeInferenceManager,
    ModelUpdates,
    save_model_to_repository,
    should_update,
)
from app.core.tensorrt_engines import EngineDelivery, EngineInfo
from app.core.utils import ModelInfoNoBinary, ModelInfoWithBinary

DET = "det_engine"
PAYLOAD = b"model-buf-1"
PAYLOAD_2 = b"model-buf-2"


def model_info(binary_id: str = "mlb_1", payload: bytes = PAYLOAD) -> ModelInfoWithBinary:
    return ModelInfoWithBinary(
        pipeline_config="pipeline: rfdetr",
        predictor_metadata='{"mode": "BOUNDING_BOX"}',
        model_binary_id=binary_id,
        model_binary_url=f"https://s3/{binary_id}",
        payload_sha384=hashlib.sha384(payload).hexdigest(),
        payload_length=len(payload),
    )


def oodd_info() -> ModelInfoWithBinary:
    return ModelInfoWithBinary(
        pipeline_config="pipeline: oodd",
        predictor_metadata="{}",
        model_binary_id="mlb_oodd",
        model_binary_url="https://s3/mlb_oodd",
        payload_sha384=hashlib.sha384(b"oodd").hexdigest(),
        payload_length=len(b"oodd"),
    )


def engine_dir(parent: str, build_key: str = "bk1") -> str:
    """A verified engine download, as EngineDelivery.download leaves it."""
    directory = tempfile.mkdtemp(prefix=te.ENGINE_DOWNLOAD_PREFIX, dir=parent)
    for name in te.ENGINE_FILES:
        Path(directory, name).write_text(build_key if name == te.ENGINE_BUILD_KEY_FILENAME else f"{name}:{build_key}")
    return directory


def write_version(model_dir: Path, version: int, binary_id: str = "mlb_1", build_key: str | None = None) -> Path:
    version_dir = model_dir / str(version)
    version_dir.mkdir(parents=True)
    (version_dir / "model_id.txt").write_text(binary_id)
    (version_dir / "model.buf").write_bytes(PAYLOAD)
    if build_key is not None:
        for name in te.ENGINE_FILES:
            (version_dir / name).write_text(build_key if name == te.ENGINE_BUILD_KEY_FILENAME else "x")
    return version_dir


# should_update


def test_a_ready_engine_not_on_disk_is_an_update(tmp_path: Path):
    write_version(tmp_path, 1)

    assert should_update(model_info(), str(tmp_path), 1) is False
    assert should_update(model_info(), str(tmp_path), 1, ready_engine_build_key="bk1") is True


def test_the_engine_already_on_disk_is_not_an_update(tmp_path: Path):
    write_version(tmp_path, 1, build_key="bk1")

    assert should_update(model_info(), str(tmp_path), 1, ready_engine_build_key="bk1") is False


def test_a_new_build_key_is_an_update(tmp_path: Path):
    write_version(tmp_path, 1, build_key="bk-1-4-8")

    assert should_update(model_info(), str(tmp_path), 1, ready_engine_build_key="bk-1-8-16") is True


def test_an_incomplete_engine_on_disk_is_an_update(tmp_path: Path):
    version_dir = write_version(tmp_path, 1, build_key="bk1")
    (version_dir / "model.engine").unlink()

    assert should_update(model_info(), str(tmp_path), 1, ready_engine_build_key="bk1") is True


def test_a_new_binary_is_an_update_with_or_without_an_engine(tmp_path: Path):
    write_version(tmp_path, 1, build_key="bk1")

    assert should_update(model_info("mlb_2"), str(tmp_path), 1) is True
    assert should_update(model_info("mlb_2"), str(tmp_path), 1, ready_engine_build_key="bk1") is True


# Staging


def test_engine_files_are_staged_with_model_buf_and_renamed_into_place(tmp_path: Path):
    source = engine_dir(str(tmp_path))

    save_model_to_repository(PAYLOAD, model_info(), str(tmp_path), 1, engine_dir=source)

    version_dir = tmp_path / "1"
    assert (version_dir / "model.buf").read_bytes() == PAYLOAD
    assert te.engine_build_key_on_disk(str(version_dir)) == "bk1"
    assert os.listdir(source) == []  # moved, not copied
    assert not [n for n in os.listdir(tmp_path) if n.startswith(".tmp-")]


def test_a_failed_engine_move_writes_no_version(tmp_path: Path):
    source = engine_dir(str(tmp_path))
    os.remove(os.path.join(source, "model.engine"))

    with pytest.raises(FileNotFoundError):
        save_model_to_repository(PAYLOAD, model_info(), str(tmp_path), 1, engine_dir=source)

    assert not (tmp_path / "1").exists()
    assert not [n for n in os.listdir(tmp_path) if n.startswith(".tmp-")]


def test_without_an_engine_a_version_has_no_engine_files(tmp_path: Path):
    save_model_to_repository(PAYLOAD, model_info(), str(tmp_path), 1)

    assert not any((tmp_path / "1" / name).exists() for name in te.ENGINE_FILES)


# update_models_if_available with engine delivery


class Repo:
    """A model repository and an EdgeInferenceManager whose engine delivery and cloud downloads are stubbed."""

    def __init__(self, root: str):
        self.root = root
        self.delivery = mock.create_autospec(EngineDelivery, instance=True)
        self.delivery.ready_engine.return_value = None
        self.delivery.download.side_effect = lambda engine, model_dir: engine_dir(model_dir, engine.build_key)
        self.manager = EdgeInferenceManager(engine_delivery=self.delivery)
        self.manager.MODEL_REPOSITORY = root
        self.primary = Path(root, DET, "primary")
        self.oodd = Path(root, DET, "oodd")
        self.payloads = {"https://s3/mlb_1": PAYLOAD, "https://s3/mlb_2": PAYLOAD_2, "https://s3/mlb_oodd": b"oodd"}
        self.downloaded: list[str] = []

    def cycle(self, primary: ModelInfoWithBinary | ModelInfoNoBinary) -> ModelUpdates:
        def download(url: str) -> bytes:
            self.downloaded.append(url)
            return self.payloads[url]

        with (
            mock.patch("app.core.edge_inference.fetch_model_info", return_value=(primary, oodd_info())),
            mock.patch("app.core.edge_inference.get_object_using_presigned_url", side_effect=download),
        ):
            return self.manager.update_models_if_available(DET)

    def versions(self, model_dir: Path) -> list[int]:
        return sorted(int(n) for n in os.listdir(model_dir) if n.isdigit())

    def leftovers(self) -> list[str]:
        return [n for n in os.listdir(self.primary) if n.startswith((".tmp-", te.ENGINE_DOWNLOAD_PREFIX))]


def ready(build_key: str = "bk1") -> EngineInfo:
    return EngineInfo(build_key=build_key, status="succeeded")


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(str(tmp_path))


def test_cold_start_serves_python_then_the_engine_arrives_as_a_primary_only_version(repo: Repo):
    assert repo.cycle(model_info()) == ModelUpdates(primary=True, oodd=True)
    assert te.engine_build_key_on_disk(str(repo.primary / "1")) is None
    repo.delivery.ready_engine.assert_called_with(DET, "mlb_1")

    repo.delivery.ready_engine.return_value = ready("bk1")
    repo.downloaded.clear()
    assert repo.cycle(model_info()) == ModelUpdates(primary=True, oodd=False)

    assert repo.versions(repo.primary) == [1, 2]
    assert repo.versions(repo.oodd) == [1]
    assert te.engine_build_key_on_disk(str(repo.primary / "2")) == "bk1"
    assert (repo.primary / "2" / "model.buf").read_bytes() == PAYLOAD
    assert (repo.primary / "2" / "model_id.txt").read_text() == "mlb_1"
    assert repo.downloaded == []  # model.buf reused from version 1
    assert repo.leftovers() == []

    # Nothing new next cycle.
    assert repo.cycle(model_info()) == ModelUpdates()
    assert repo.versions(repo.primary) == [1, 2]


def test_the_staged_engine_is_passed_along_so_steady_state_polling_can_be_throttled(repo: Repo):
    repo.delivery.ready_engine.return_value = ready("bk1")
    repo.cycle(model_info())  # nothing staged yet: the server is asked without a current build
    repo.delivery.ready_engine.assert_called_with(DET, "mlb_1")

    repo.cycle(model_info())
    repo.delivery.ready_engine.assert_called_with(DET, "mlb_1", current_engine_build_key="bk1")

    # A new binary has no engine on disk yet, so it is not throttled.
    repo.delivery.ready_engine.return_value = None
    repo.cycle(model_info("mlb_2", PAYLOAD_2))
    repo.delivery.ready_engine.assert_called_with(DET, "mlb_2")


def test_a_new_build_key_writes_another_version(repo: Repo):
    repo.delivery.ready_engine.return_value = ready("bk-1-4-8")
    repo.cycle(model_info())
    assert te.engine_build_key_on_disk(str(repo.primary / "1")) == "bk-1-4-8"

    repo.delivery.ready_engine.return_value = ready("bk-1-8-16")
    assert repo.cycle(model_info()) == ModelUpdates(primary=True)

    assert te.engine_build_key_on_disk(str(repo.primary / "2")) == "bk-1-8-16"


def test_a_failed_engine_download_for_the_same_binary_writes_nothing(repo: Repo):
    repo.cycle(model_info())
    repo.delivery.ready_engine.return_value = ready()
    repo.delivery.download.side_effect = None
    repo.delivery.download.return_value = None

    assert repo.cycle(model_info()) == ModelUpdates()

    assert repo.versions(repo.primary) == [1]


def test_a_new_binary_whose_engine_fails_to_download_still_updates_in_python_mode(repo: Repo):
    repo.cycle(model_info())
    repo.delivery.ready_engine.return_value = ready("bk-mlb2")
    repo.delivery.download.side_effect = None
    repo.delivery.download.return_value = None

    assert repo.cycle(model_info("mlb_2", PAYLOAD_2)) == ModelUpdates(primary=True)

    assert (repo.primary / "2" / "model.buf").read_bytes() == PAYLOAD_2
    assert te.engine_build_key_on_disk(str(repo.primary / "2")) is None


def test_a_new_binary_with_a_ready_engine_gets_both_in_one_version(repo: Repo):
    repo.cycle(model_info())
    repo.delivery.ready_engine.return_value = ready("bk-mlb2")

    repo.cycle(model_info("mlb_2", PAYLOAD_2))

    assert (repo.primary / "2" / "model.buf").read_bytes() == PAYLOAD_2
    assert te.engine_build_key_on_disk(str(repo.primary / "2")) == "bk-mlb2"
    assert "https://s3/mlb_2" in repo.downloaded


def test_a_failure_while_saving_keeps_the_current_version_and_cleans_up(repo: Repo):
    repo.cycle(model_info())
    repo.delivery.ready_engine.return_value = ready()

    with mock.patch("app.core.edge_inference.save_models_to_repository", side_effect=OSError("disk full")):
        with pytest.raises(OSError):
            repo.cycle(model_info())

    assert repo.versions(repo.primary) == [1]
    assert repo.leftovers() == []


def test_oodd_models_never_get_an_engine(repo: Repo):
    repo.delivery.ready_engine.return_value = ready()

    repo.cycle(model_info())

    assert all(call.args[1] == "mlb_1" for call in repo.delivery.ready_engine.call_args_list)
    assert not any((repo.oodd / "1" / name).exists() for name in te.ENGINE_FILES)


def test_detectors_without_a_binary_never_ask_for_an_engine(repo: Repo):
    no_binary = ModelInfoNoBinary(pipeline_config="pipeline: zero-shot", predictor_metadata="{}")

    repo.cycle(no_binary)

    repo.delivery.ready_engine.assert_not_called()


def test_an_engine_check_that_raises_keeps_python_mode(repo: Repo):
    repo.delivery.ready_engine.side_effect = RuntimeError("unexpected")

    assert repo.cycle(model_info()) == ModelUpdates(primary=True, oodd=True)
    assert te.engine_build_key_on_disk(str(repo.primary / "1")) is None


def test_a_corrupted_model_buf_on_disk_is_downloaded_again(repo: Repo):
    repo.cycle(model_info())
    (repo.primary / "1" / "model.buf").write_bytes(b"bit rot")
    repo.delivery.ready_engine.return_value = ready()
    repo.downloaded.clear()

    repo.cycle(model_info())

    assert repo.downloaded == ["https://s3/mlb_1"]
    assert (repo.primary / "2" / "model.buf").read_bytes() == PAYLOAD


def test_without_engine_delivery_nothing_changes(tmp_path: Path):
    manager = EdgeInferenceManager()
    manager.MODEL_REPOSITORY = str(tmp_path)
    with (
        mock.patch("app.core.edge_inference.fetch_model_info", return_value=(model_info(), oodd_info())),
        mock.patch("app.core.edge_inference.get_object_using_presigned_url", side_effect=[PAYLOAD, b"oodd"]),
    ):
        assert manager.update_models_if_available(DET) == ModelUpdates(primary=True, oodd=True)
        assert manager.update_models_if_available(DET) == ModelUpdates()
