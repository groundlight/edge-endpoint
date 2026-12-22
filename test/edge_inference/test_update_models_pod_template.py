"""The model updater moves existing inference deployments to the configured pod template."""

from unittest.mock import MagicMock, patch

import pytest

from app.core.edge_inference import ModelUpdates
from app.model_updater import update_models

DET = "det_abc"
NO_NEW_MODELS = ModelUpdates()
BOTH_NEW = ModelUpdates(primary=True, oodd=True)


def _deployment_manager(
    primary_outdated: bool, oodd_outdated: bool, primary_behind: bool = False, oodd_behind: bool = False
) -> MagicMock:
    """A deployment manager whose existing primary and OODD deployments have outdated pod templates or not, and
    were rolled out for the model version on disk or an older one."""
    deployments = {"primary": MagicMock(name="primary"), "oodd": MagicMock(name="oodd")}
    outdated = {id(deployments["primary"]): primary_outdated, id(deployments["oodd"]): oodd_outdated}
    behind = {id(deployments["primary"]): primary_behind, id(deployments["oodd"]): oodd_behind}
    mgr = MagicMock()
    mgr.get_inference_deployment.side_effect = lambda deployment_name: deployments[
        "oodd" if "oodd" in deployment_name else "primary"
    ]
    mgr.pod_template_is_outdated.side_effect = lambda deployment: outdated[id(deployment)]
    mgr.model_version_is_behind.side_effect = lambda deployment, detector_id, is_oodd=False: behind[id(deployment)]
    return mgr


def _check(mgr: MagicMock, new_model: ModelUpdates) -> None:
    edge_inference_manager = MagicMock()
    edge_inference_manager.update_models_if_available.return_value = new_model
    with patch.object(update_models.time, "sleep"):
        update_models._check_new_models_and_inference_deployments(
            detector_id=DET,
            edge_inference_manager=edge_inference_manager,
            deployment_manager=mgr,
            db_manager=MagicMock(),
            separate_oodd_inference=True,
        )


@pytest.fixture
def delete_old_model_versions():
    with patch.object(update_models, "delete_old_model_versions") as delete:
        yield delete


def test_moves_deployments_with_outdated_pod_templates(delete_old_model_versions):
    mgr = _deployment_manager(primary_outdated=True, oodd_outdated=True)
    # Rollout not started for either deployment, then complete for both, then the final readiness check.
    mgr.is_inference_deployment_rollout_complete.side_effect = [False, False, True, True, True, True]

    _check(mgr, new_model=NO_NEW_MODELS)

    assert [c.kwargs for c in mgr.rerender_inference_deployment.call_args_list] == [
        {"detector_id": DET},
        {"detector_id": DET, "is_oodd": True},
    ]
    mgr.update_inference_deployment.assert_not_called()
    delete_old_model_versions.assert_not_called()


def test_moves_both_deployments_when_only_one_is_outdated():
    """Both are re-rendered, which restarts both, so the rollout wait, which watches both, sees both roll."""
    mgr = _deployment_manager(primary_outdated=False, oodd_outdated=True)
    mgr.is_inference_deployment_rollout_complete.side_effect = [False, False, True, True, True, True]

    _check(mgr, new_model=NO_NEW_MODELS)

    assert mgr.rerender_inference_deployment.call_count == 2


def test_leaves_up_to_date_deployments_alone():
    mgr = _deployment_manager(primary_outdated=False, oodd_outdated=False)
    mgr.is_inference_deployment_rollout_complete.return_value = True

    _check(mgr, new_model=NO_NEW_MODELS)

    mgr.rerender_inference_deployment.assert_not_called()
    mgr.update_inference_deployment.assert_not_called()


def test_a_new_model_for_an_up_to_date_deployment_is_rolled_out_as_before(delete_old_model_versions):
    mgr = _deployment_manager(primary_outdated=False, oodd_outdated=False)
    mgr.is_inference_deployment_rollout_complete.side_effect = [False, False, True, True, True, True]

    _check(mgr, new_model=BOTH_NEW)

    mgr.rerender_inference_deployment.assert_not_called()
    assert mgr.update_inference_deployment.call_count == 2
    delete_old_model_versions.assert_called_once()


def test_a_new_primary_version_rolls_only_the_primary_deployment(delete_old_model_versions):
    """A TensorRT engine arriving for the same binary is a new primary version only; the OODD pod keeps running."""
    mgr = _deployment_manager(primary_outdated=False, oodd_outdated=False)
    watched = []

    def rollout_complete(deployment_name: str) -> bool:
        watched.append(deployment_name)
        return len(watched) > 1  # not started on the first poll, complete afterwards

    mgr.is_inference_deployment_rollout_complete.side_effect = rollout_complete

    _check(mgr, new_model=ModelUpdates(primary=True))

    assert [c.kwargs for c in mgr.update_inference_deployment.call_args_list] == [{"detector_id": DET}]
    assert not any("oodd" in name for name in watched[:3])  # the rollout waits only watch the primary
    delete_old_model_versions.assert_called_once()


def test_a_new_oodd_version_rolls_only_the_oodd_deployment(delete_old_model_versions):
    mgr = _deployment_manager(primary_outdated=False, oodd_outdated=False)
    mgr.is_inference_deployment_rollout_complete.side_effect = [False, True, True, True]

    _check(mgr, new_model=ModelUpdates(oodd=True))

    assert [c.kwargs for c in mgr.update_inference_deployment.call_args_list] == [{"detector_id": DET, "is_oodd": True}]


def test_an_outdated_template_moves_both_deployments_even_with_a_primary_only_model(delete_old_model_versions):
    mgr = _deployment_manager(primary_outdated=True, oodd_outdated=False)
    mgr.is_inference_deployment_rollout_complete.side_effect = [False, False, True, True, True, True]

    _check(mgr, new_model=ModelUpdates(primary=True))

    assert mgr.rerender_inference_deployment.call_count == 2
    mgr.update_inference_deployment.assert_not_called()
    delete_old_model_versions.assert_called_once()


def test_a_deployment_behind_the_model_version_on_disk_rolls(delete_old_model_versions):
    mgr = _deployment_manager(primary_outdated=False, oodd_outdated=False, primary_behind=True)
    mgr.is_inference_deployment_rollout_complete.side_effect = [False, True, True, True]

    _check(mgr, new_model=NO_NEW_MODELS)

    assert [c.kwargs for c in mgr.update_inference_deployment.call_args_list] == [{"detector_id": DET}]
    mgr.rerender_inference_deployment.assert_not_called()
    delete_old_model_versions.assert_called_once()


def test_an_oodd_deployment_behind_the_model_version_on_disk_rolls(delete_old_model_versions):
    mgr = _deployment_manager(primary_outdated=False, oodd_outdated=False, oodd_behind=True)
    mgr.is_inference_deployment_rollout_complete.side_effect = [False, True, True, True]

    _check(mgr, new_model=NO_NEW_MODELS)

    assert [c.kwargs for c in mgr.update_inference_deployment.call_args_list] == [{"detector_id": DET, "is_oodd": True}]


def test_deployments_on_the_model_version_on_disk_do_not_roll(delete_old_model_versions):
    mgr = _deployment_manager(primary_outdated=False, oodd_outdated=False)
    mgr.is_inference_deployment_rollout_complete.return_value = True

    _check(mgr, new_model=NO_NEW_MODELS)

    assert mgr.model_version_is_behind.call_count == 2
    mgr.update_inference_deployment.assert_not_called()
    mgr.rerender_inference_deployment.assert_not_called()
    delete_old_model_versions.assert_not_called()


def test_a_primary_version_saved_before_a_failed_oodd_save_rolls_on_the_retry(delete_old_model_versions):
    """The primary version is committed, then the OODD save raises; the next cycle reports only the OODD model."""
    on_disk = {"primary": 1, "oodd": 1}
    rolled_out = {"primary": 1, "oodd": 1}
    mgr = _deployment_manager(primary_outdated=False, oodd_outdated=False)
    deployments = {"primary": mgr.get_inference_deployment("primary"), "oodd": mgr.get_inference_deployment("oodd")}

    def kind(deployment) -> str:
        return "primary" if deployment is deployments["primary"] else "oodd"

    def update(detector_id: str, is_oodd: bool = False) -> None:
        name = "oodd" if is_oodd else "primary"
        rolled_out[name] = on_disk[name]

    mgr.model_version_is_behind.side_effect = (
        lambda deployment, detector_id, is_oodd=False: rolled_out[kind(deployment)] != on_disk[kind(deployment)]
    )
    mgr.update_inference_deployment.side_effect = update
    mgr.is_inference_deployment_rollout_complete.side_effect = [False, False, True, True, True, True]

    def partial_save(detector_id: str) -> ModelUpdates:
        on_disk["primary"] = 2
        raise RuntimeError("OODD save failed")

    edge_inference_manager = MagicMock()
    edge_inference_manager.update_models_if_available.side_effect = partial_save
    with pytest.raises(RuntimeError):
        update_models._check_new_models_and_inference_deployments(
            detector_id=DET,
            edge_inference_manager=edge_inference_manager,
            deployment_manager=mgr,
            db_manager=MagicMock(),
            separate_oodd_inference=True,
        )
    mgr.update_inference_deployment.assert_not_called()

    def oodd_saved(detector_id: str) -> ModelUpdates:
        on_disk["oodd"] = 2
        return ModelUpdates(oodd=True)

    edge_inference_manager.update_models_if_available.side_effect = oodd_saved
    with patch.object(update_models.time, "sleep"):
        update_models._check_new_models_and_inference_deployments(
            detector_id=DET,
            edge_inference_manager=edge_inference_manager,
            deployment_manager=mgr,
            db_manager=MagicMock(),
            separate_oodd_inference=True,
        )

    assert [c.kwargs for c in mgr.update_inference_deployment.call_args_list] == [
        {"detector_id": DET},
        {"detector_id": DET, "is_oodd": True},
    ]
    assert rolled_out == {"primary": 2, "oodd": 2}
