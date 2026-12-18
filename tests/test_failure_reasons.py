import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from snakemake_executor_plugin_slurm import Executor


class _NoopAsyncContext:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _make_executor(status_command="sacct", requeue=False):
    executor = Executor.__new__(Executor)
    executor.logger = MagicMock()
    executor.run_uuid = "run-uuid"
    executor.status_rate_limiter = _NoopAsyncContext()
    executor.get_status_command = lambda: status_command
    executor.next_seconds_between_status_checks = 40
    executor._status_query_calls = 0
    executor._status_query_failures = 0
    executor._status_query_total_seconds = 0.0
    executor._status_query_min_seconds = None
    executor._status_query_max_seconds = 0.0
    executor._status_query_cycle_rows = []
    executor._preemption_warning = False
    executor._failed_nodes = set()
    executor.report_job_success = MagicMock()
    executor.report_job_error = MagicMock()
    executor.workflow = SimpleNamespace(
        executor_settings=SimpleNamespace(
            status_attempts=1,
            init_seconds_before_status_checks=40,
            keep_successful_logs=True,
            requeue=requeue,
        )
    )
    return executor


def _patch_status_env(monkeypatch, status_dict, sacct_available=True):
    async def _mock_query(command, logger):
        return (status_dict, 0.01)

    monkeypatch.setattr("snakemake_executor_plugin_slurm.query_job_status", _mock_query)
    monkeypatch.setattr(
        "snakemake_executor_plugin_slurm.query_job_status_sacct",
        lambda run_uuid: "mock_sacct_command",
    )
    monkeypatch.setattr(
        "snakemake_executor_plugin_slurm.query_job_status_squeue",
        lambda run_uuid: "mock_squeue_command",
    )
    monkeypatch.setattr("snakemake_executor_plugin_slurm.get_min_job_age", lambda: 300)
    monkeypatch.setattr(
        "snakemake_executor_plugin_slurm.is_query_tool_available",
        lambda tool: sacct_available if tool == "sacct" else True,
    )


def _collect_remaining(executor, active_jobs):
    async def _run():
        return [job async for job in executor.check_active_jobs(active_jobs)]

    return asyncio.run(_run())


def test_multiple_failed_array_tasks_batched_into_single_sacct_call(monkeypatch):
    """Multiple failed array tasks issue one batched sacct query and map each task."""
    executor = _make_executor()
    status = {"2000_1": "FAILED", "2000_2": "OUT_OF_MEMORY", "2000_3": "TIMEOUT"}
    _patch_status_env(monkeypatch, status)

    mock_run = MagicMock(
        return_value=subprocess.CompletedProcess(
            args=["sacct"],
            returncode=0,
            stdout=(
                "2000_1|FAILED|1:0|NonZeroExitCode\n"
                "2000_1.batch|FAILED|1:0|None\n"
                "2000_2.0|OUT_OF_MEMORY|0:125|OutOfMemory\n"
                "2000_3|TIMEOUT|0:0|TimeLimit\n"
            ),
            stderr="",
        )
    )
    monkeypatch.setattr("snakemake_executor_plugin_slurm.subprocess.run", mock_run)

    jobs = [
        SimpleNamespace(
            external_jobid=f"2000_{i}",
            aux={"slurm_logfile": Path(f"2000_{i}.log")},
        )
        for i in range(1, 4)
    ]

    remaining = _collect_remaining(executor, jobs)

    assert remaining == []
    mock_run.assert_called_once()
    cmd = mock_run.call_args[0][0]
    assert cmd == [
        "sacct",
        "-j",
        "2000_1,2000_2,2000_3",
        "--noheader",
        "--parsable2",
        "--format=JobID,State,ExitCode,Reason",
    ]
    assert executor.report_job_error.call_count == 3

    calls_by_id = {
        c.args[0].external_jobid: c.kwargs
        for c in executor.report_job_error.call_args_list
    }
    assert "2000_1: FAILED (exit 1:0), NonZeroExitCode" in calls_by_id["2000_1"]["msg"]
    assert "2000_1.batch: FAILED (exit 1:0)" in calls_by_id["2000_1"]["msg"]
    assert calls_by_id["2000_1"]["aux_logs"] == ["2000_1.log"]

    assert (
        "2000_2.0: OUT_OF_MEMORY (exit 0:125), OutOfMemory"
        in calls_by_id["2000_2"]["msg"]
    )
    assert calls_by_id["2000_2"]["aux_logs"] == ["2000_2.log"]

    assert "2000_3: TIMEOUT (exit 0:0), TimeLimit" in calls_by_id["2000_3"]["msg"]
    assert calls_by_id["2000_3"]["aux_logs"] == ["2000_3.log"]


def test_cancelled_array_tasks_skip_sacct_reason_query(monkeypatch):
    """CANCELLED array tasks report errors without invoking sacct reason lookup."""
    executor = _make_executor()
    status = {"3000_1": "CANCELLED", "3000_2": "CANCELLED", "3000_3": "CANCELLED"}
    _patch_status_env(monkeypatch, status)

    mock_run = MagicMock()
    monkeypatch.setattr("snakemake_executor_plugin_slurm.subprocess.run", mock_run)

    jobs = [
        SimpleNamespace(
            external_jobid=f"3000_{i}",
            aux={"slurm_logfile": Path(f"3000_{i}.log")},
        )
        for i in range(1, 4)
    ]

    remaining = _collect_remaining(executor, jobs)

    assert remaining == []
    mock_run.assert_not_called()
    assert executor.report_job_error.call_count == 3
    for i, c in enumerate(executor.report_job_error.call_args_list, start=1):
        assert f"3000_{i}" in c.kwargs["msg"]
        assert "CANCELLED" in c.kwargs["msg"]
        assert c.kwargs["aux_logs"] == [f"3000_{i}.log"]


def test_mixed_failed_and_cancelled_tasks_only_query_non_cancelled(monkeypatch):
    """Mixed failures batch only non-cancelled IDs into sacct and report all jobs."""
    executor = _make_executor()
    status = {
        "4000_1": "FAILED",
        "4000_2": "CANCELLED",
        "4000_3": "TIMEOUT",
    }
    _patch_status_env(monkeypatch, status)

    mock_run = MagicMock(
        return_value=subprocess.CompletedProcess(
            args=["sacct"],
            returncode=0,
            stdout=(
                "4000_1|FAILED|2:0|NonZeroExitCode\n4000_3|TIMEOUT|0:0|TimeLimit\n"
            ),
            stderr="",
        )
    )
    monkeypatch.setattr("snakemake_executor_plugin_slurm.subprocess.run", mock_run)

    jobs = [
        SimpleNamespace(
            external_jobid=f"4000_{i}",
            aux={"slurm_logfile": Path(f"4000_{i}.log")},
        )
        for i in range(1, 4)
    ]

    remaining = _collect_remaining(executor, jobs)

    assert remaining == []
    mock_run.assert_called_once()
    cmd = mock_run.call_args[0][0]
    assert "-j" in cmd
    assert cmd[cmd.index("-j") + 1] == "4000_1,4000_3"
    assert executor.report_job_error.call_count == 3


def test_sacct_reason_query_chunks_by_batch_size(monkeypatch):
    """Failed jobs exceeding _SACCT_REASON_BATCH_SIZE are queried in bounded chunks."""
    monkeypatch.setattr("snakemake_executor_plugin_slurm._SACCT_REASON_BATCH_SIZE", 2)
    executor = _make_executor()
    status = {str(5000 + i): "FAILED" for i in range(5)}
    _patch_status_env(monkeypatch, status)

    def _fake_run(cmd, **kwargs):
        ids_arg = cmd[cmd.index("-j") + 1]
        lines = [f"{jid}|FAILED|1:0|NonZeroExitCode" for jid in ids_arg.split(",")]
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout="\n".join(lines), stderr=""
        )

    mock_run = MagicMock(side_effect=_fake_run)
    monkeypatch.setattr("snakemake_executor_plugin_slurm.subprocess.run", mock_run)

    jobs = [
        SimpleNamespace(
            external_jobid=str(5000 + i),
            aux={"slurm_logfile": Path(f"500{i}.log")},
        )
        for i in range(5)
    ]

    remaining = _collect_remaining(executor, jobs)

    assert remaining == []
    assert mock_run.call_count == 3
    queried_batches = [
        c[0][0][c[0][0].index("-j") + 1] for c in mock_run.call_args_list
    ]
    assert queried_batches == ["5000,5001", "5002,5003", "5004"]
    assert executor.report_job_error.call_count == 5


def test_sacct_reason_lookup_failures_fall_back_to_unknown(monkeypatch):
    """Missing sacct or nonzero exit logs a warning and reports Unknown reason."""
    for outcome in (
        FileNotFoundError("sacct missing"),
        subprocess.CompletedProcess(
            args=["sacct"], returncode=1, stdout="", stderr="slurmdbd down"
        ),
    ):
        executor = _make_executor()
        _patch_status_env(monkeypatch, {"6000": "FAILED"})
        if isinstance(outcome, Exception):
            mock_run = MagicMock(side_effect=outcome)
        else:
            mock_run = MagicMock(return_value=outcome)
        monkeypatch.setattr("snakemake_executor_plugin_slurm.subprocess.run", mock_run)

        job = SimpleNamespace(
            external_jobid="6000",
            aux={"slurm_logfile": Path("6000.log")},
        )

        remaining = _collect_remaining(executor, [job])

        assert remaining == []
        executor.logger.warning.assert_called()
        executor.report_job_error.assert_called_once()
        msg = executor.report_job_error.call_args.kwargs["msg"]
        assert "Reason: Unknown." in msg


def test_non_sacct_status_command_skips_reason_query(monkeypatch):
    """When status command is squeue, no sacct reason lookup is performed."""
    executor = _make_executor(status_command="squeue")
    _patch_status_env(monkeypatch, {"7000": "FAILED"}, sacct_available=False)

    mock_run = MagicMock()
    monkeypatch.setattr("snakemake_executor_plugin_slurm.subprocess.run", mock_run)

    job = SimpleNamespace(
        external_jobid="7000",
        aux={"slurm_logfile": Path("7000.log")},
    )

    remaining = _collect_remaining(executor, [job])

    assert remaining == []
    mock_run.assert_not_called()
    msg = executor.report_job_error.call_args.kwargs["msg"]
    assert "Detailed failure reason unavailable (status command is not 'sacct')." in msg


def test_node_fail_adds_failed_nodes_to_exclusion_set(monkeypatch):
    """NODE_FAIL updates executor._failed_nodes and reports error when not requeuing."""
    executor = _make_executor(requeue=False)
    _patch_status_env(monkeypatch, {"8000": "NODE_FAIL"})
    monkeypatch.setattr(
        "snakemake_executor_plugin_slurm.add_failing_nodes",
        lambda jobid: {"node01", "node02"},
    )

    job = SimpleNamespace(
        external_jobid="8000",
        aux={"slurm_logfile": Path("8000.log")},
    )

    remaining = _collect_remaining(executor, [job])

    assert remaining == []
    assert executor._failed_nodes == {"node01", "node02"}
    executor.report_job_error.assert_called_once()
