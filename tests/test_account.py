"""Unit tests for get_account_arg() method."""

import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from snakemake_interface_common.exceptions import WorkflowError

from snakemake_executor_plugin_slurm import Executor
from snakemake_executor_plugin_slurm.accounts import get_account, validate_account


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

    @patch("snakemake_executor_plugin_slurm.get_account")
    @patch("snakemake_executor_plugin_slurm.validate_account")
    def test_explicit_account_validation_is_cached(
        self, mock_validate_account, mock_get_account
    ):
        """Repeated submissions for the same slurm_account validate only once."""
        executor = self._make_executor_stub()
        mock_validate_account.return_value = "myaccount"
        job1 = _make_mock_job(slurm_account="myaccount")
        job2 = _make_mock_job(slurm_account="myaccount")

        assert next(executor.get_account_arg(job1)) == " -A myaccount"
        assert next(executor.get_account_arg(job2)) == " -A myaccount"
        mock_validate_account.assert_called_once_with("myaccount", executor.logger)

    @patch("snakemake_executor_plugin_slurm.get_account")
    @patch("snakemake_executor_plugin_slurm.validate_account")
    def test_no_account_suppresses_explicit_and_guessed_accounts(
        self, mock_validate_account, mock_get_account
    ):
        """--slurm-no-account yields '' and skips both guessing and validation."""
        executor = self._make_executor_stub()
        executor.workflow = SimpleNamespace(
            executor_settings=SimpleNamespace(no_account=True)
        )

        explicit_job = _make_mock_job(slurm_account="myaccount")
        guessed_job = _make_mock_job()

        assert next(executor.get_account_arg(explicit_job)) == ""
        assert next(executor.get_account_arg(guessed_job)) == ""
        mock_validate_account.assert_not_called()
        mock_get_account.assert_not_called()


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

    @patch("snakemake_executor_plugin_slurm.accounts.subprocess.check_output")
    def test_validate_account_falls_back_to_sshare_when_sacctmgr_missing(
        self, mock_check_output
    ):
        logger = MagicMock()
        mock_check_output.side_effect = [
            FileNotFoundError("sacctmgr not found"),
            "nhr-zdvhpc\nki-workflow\n",
        ]

        assert validate_account("ki-workflow", logger) == "ki-workflow"


class TestGetAccount:
    @patch("snakemake_executor_plugin_slurm.accounts.subprocess.check_output")
    def test_get_account_returns_last_non_empty_line(self, mock_check_output):
        logger = MagicMock()
        mock_check_output.return_value = "old_account\nrecent_account\n\n"

        account = get_account(logger)

        assert account == "recent_account"
        cmd = mock_check_output.call_args[0][0]
        assert "|" not in cmd
        assert "tail" not in cmd

    @patch("snakemake_executor_plugin_slurm.accounts.subprocess.check_output")
    def test_get_account_returns_none_when_sacct_missing(self, mock_check_output):
        logger = MagicMock()
        mock_check_output.side_effect = FileNotFoundError("sacct not found")

        assert get_account(logger) is None
        logger.warning.assert_called_once()
