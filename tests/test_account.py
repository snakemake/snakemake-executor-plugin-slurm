"""Unit tests for get_account_arg() method."""

import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import pytest
from snakemake_interface_common.exceptions import WorkflowError

from snakemake_executor_plugin_slurm import Executor
from snakemake_executor_plugin_slurm.accounts import validate_account


class _Resources(dict):
    """Dict-like resources with attribute access for known keys only."""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as e:
            raise AttributeError(name) from e


def _make_mock_job(
    rule_name="myrule", name=None, wildcards=None, jobid=1, is_group=False, **resources
):
    """Return a minimal mock job compatible with get_account_arg."""
    mock_resources = _Resources(resources)

    mock_rule = MagicMock()
    mock_rule.name = rule_name

    job = MagicMock()
    job.resources = mock_resources
    job.rule = mock_rule
    job.name = name if name is not None else rule_name
    job.wildcards = wildcards if wildcards is not None else {}
    job.is_group.return_value = is_group
    job.threads = resources.get("threads", 1)
    job.jobid = jobid
    return job


class TestGetAccountArg:
    """Tests for get_account_arg() method handling string and integer accounts."""

    def _make_executor_stub(self):
        """Return a minimal Executor stub."""
        executor = Executor.__new__(Executor)
        executor.logger = MagicMock()
        executor._fallback_account_arg = None
        executor._account_lock = threading.Lock()
        return executor

    # Patches prevent actual SLURM command execution (sacct/sacctmgr).
    # - get_account() would call 'sacct' to guess account from recent jobs.
    # - test_account() would call 'sacctmgr' or 'sshare' to validate account.
    # Mocks allow testing without a live SLURM cluster.
    @patch("snakemake_executor_plugin_slurm.get_account")
    @patch("snakemake_executor_plugin_slurm.validate_account")
    def test_string_account(self, mock_validate_account, mock_get_account, tmp_path):
        """String account values work correctly."""
        executor = self._make_executor_stub()
        job = _make_mock_job(slurm_account="123456789")
        result = next(executor.get_account_arg(job))
        assert result == " -A 123456789"
        mock_validate_account.assert_called_with("123456789", executor.logger)

    @patch("snakemake_executor_plugin_slurm.get_account")
    @patch("snakemake_executor_plugin_slurm.validate_account")
    def test_integer_account(self, mock_validate_account, mock_get_account, tmp_path):
        """Integer account values (from YAML parsing) work correctly."""
        executor = self._make_executor_stub()
        job = _make_mock_job(slurm_account=123456789)
        result = next(executor.get_account_arg(job))
        assert result == " -A 123456789"
        mock_validate_account.assert_called_with("123456789", executor.logger)

    @patch("snakemake_executor_plugin_slurm.get_account")
    @patch("snakemake_executor_plugin_slurm.validate_account")
    def test_multiple_accounts_string(
        self, mock_validate_account, mock_get_account, tmp_path
    ):
        """Multiple string accounts work correctly."""
        executor = self._make_executor_stub()
        job = _make_mock_job(slurm_account="acc1,acc2 acc3")
        results = list(executor.get_account_arg(job))
        assert results == [" -A acc1", " -A acc2", " -A acc3"]

    @patch("snakemake_executor_plugin_slurm.get_account")
    @patch("snakemake_executor_plugin_slurm.validate_account")
    def test_guessed_account_uses_canonical_value(
        self, mock_validate_account, mock_get_account, tmp_path
    ):
        """Guessed accounts use the canonical validated value in the sbatch arg."""
        executor = self._make_executor_stub()
        job = _make_mock_job()

        mock_get_account.return_value = "nhr_zdvhpc"
        mock_validate_account.return_value = "nhr-zdvhpc"

        result = next(executor.get_account_arg(job))
        assert result == " -A nhr-zdvhpc"

    @patch("snakemake_executor_plugin_slurm.accounts.subprocess.check_output")
    def test_concurrent_failed_account_guess_is_logged_once(self, mock_check_output):
        executor = self._make_executor_stub()
        job = _make_mock_job()
        started = threading.Event()
        second_started = threading.Event()
        second_lookup = threading.Event()
        release = threading.Event()

        def fail_lookup(*args, **kwargs):
            if started.is_set():
                second_lookup.set()
            started.set()
            assert release.wait(timeout=5)
            raise subprocess.CalledProcessError(1, ["sacct"], stderr="unavailable")

        def submit_second():
            second_started.set()
            return next(executor.get_account_arg(job))

        mock_check_output.side_effect = fail_lookup
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(lambda: next(executor.get_account_arg(job)))
            assert started.wait(timeout=5)
            second = pool.submit(submit_second)
            assert second_started.wait(timeout=5)
            second_lookup.wait(timeout=0.2)
            release.set()
            assert [first.result(), second.result()] == ["", ""]

        mock_check_output.assert_called_once()
        messages = [call.args[0] for call in executor.logger.warning.call_args_list]
        assert sum("No SLURM account given" in message for message in messages) == 1
        assert sum("No account was given" in message for message in messages) == 1
        assert (
            sum("Unable to guess SLURM account" in message for message in messages) == 1
        )


class TestValidateAccount:
    @patch("snakemake_executor_plugin_slurm.accounts.subprocess.check_output")
    def test_validate_account_accepts_existing_account(self, mock_check_output):
        logger = MagicMock()
        mock_check_output.return_value = "nhr-zdvhpc\nki-workflow\n"

        assert validate_account("nhr-zdvhpc", logger) == "nhr-zdvhpc"

    @patch("snakemake_executor_plugin_slurm.accounts.subprocess.check_output")
    def test_validate_account_falls_back_to_sshare(self, mock_check_output):
        logger = MagicMock()
        mock_check_output.side_effect = [
            subprocess.CalledProcessError(1, ["sacctmgr"], stderr="boom"),
            "nhr-zdvhpc\nki-workflow\n",
        ]

        assert validate_account("ki-workflow", logger) == "ki-workflow"

    @patch("snakemake_executor_plugin_slurm.accounts.subprocess.check_output")
    def test_validate_account_rejects_unknown_account(self, mock_check_output):
        logger = MagicMock()
        mock_check_output.return_value = "nhr-zdvhpc\nki-workflow\n"

        with pytest.raises(WorkflowError, match="appears to be invalid"):
            validate_account("does-not-exist", logger)

    @patch("snakemake_executor_plugin_slurm.accounts.subprocess.check_output")
    def test_validate_account_returns_empty_string_when_no_accounts_exist(
        self, mock_check_output
    ):
        logger = MagicMock()
        mock_check_output.return_value = "\n"

        assert validate_account("anything", logger) == ""
        logger.warning.assert_called_once()
