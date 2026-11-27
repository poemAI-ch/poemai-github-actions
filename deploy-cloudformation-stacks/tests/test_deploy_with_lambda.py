import logging
from io import BytesIO, StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import botocore.exceptions
import networkx as nx
import pytest
import yaml
from deploy_with_lambda_call import (
    deploy,
    deploy_stack,
    do_dump,
    do_dump_graph,
    invoke_lambda_with_backoff,
    resolve_version_with_hash_support,
    validate_deployment_response,
)

_logger = logging.getLogger(__name__)


def test_deploy(tmpdir):

    tempdir = Path(tmpdir)
    environment = "devops"
    envdir = tempdir / environment

    envdir.mkdir(parents=True, exist_ok=True)

    with patch("deploy_with_lambda_call.boto3") as boto3_mock:

        stacks = {
            "environment": "devops",
            "stacks": [
                {
                    "stack_name": "test-stack",
                }
            ],
        }
        stacks_file = envdir / "stacks.yaml"
        with open(stacks_file, "w") as f:
            yaml.dump(stacks, f)

        stack_template = {
            "Resources": {
                "MyBucket": {
                    "Type": "AWS::S3::Bucket",
                    "Properties": {"BucketName": "my-bucket"},
                }
            }
        }

        stack_template_file = envdir / "test_stack.yaml"

        with open(stack_template_file, "w") as f:
            yaml.dump(stack_template, f)

        # print the content of the directory
        for path in tempdir.rglob("*"):
            _logger.info(f"Path: {path}")

        config = yaml.safe_load(open(stacks_file))
        do_dump_graph(config, stacks_file.as_posix())


def test_deploy_2(tmpdir):

    tempdir = Path(tmpdir)
    environment = "devops"
    envdir = tempdir / environment

    envdir.mkdir(parents=True, exist_ok=True)

    with patch("deploy_with_lambda_call.boto3", name="boto3_mock") as boto3_mock:
        lambda_client_mock = MagicMock()
        boto3_mock.client.return_value = lambda_client_mock

        # Set up the exception as a real Exception class
        lambda_client_mock.exceptions = MagicMock()

        class TooManyRequestsException(Exception):
            def __init__(self, message):
                super().__init__(message)
                self.message = message

        lambda_client_mock.exceptions.TooManyRequestsException = (
            TooManyRequestsException
        )

        # Mock the invoke() return value
        payload_content = '[{"stack_name": "test-stack-devops", "status": "success"}]'
        payload_stream = BytesIO(payload_content.encode("utf-8"))
        payload_mock = MagicMock()
        payload_mock.read.return_value = payload_stream.read()
        payload_mock.decode = lambda encoding="utf-8": payload_content

        lambda_client_mock.invoke.return_value = {"Payload": payload_mock}

        cf_client_mock = MagicMock()

        # Patch boto3.client to return cf_client_mock when called with "cloudformation"
        def client_side_effect(service_name, *args, **kwargs):
            if service_name == "lambda":
                return lambda_client_mock
            elif service_name == "cloudformation":
                return cf_client_mock
            else:
                raise ValueError(f"Unknown service: {service_name}")

        boto3_mock.client.side_effect = client_side_effect

        cf_client_mock.describe_stacks.return_value = {
            "Stacks": [{"StackStatus": "CREATE_COMPLETE"}]
        }

        stacks = {
            "environment": "devops",
            "stacks": [
                {
                    "stack_name": "test-stack",
                }
            ],
        }
        stacks_file = envdir / "stacks.yaml"
        with open(stacks_file, "w") as f:
            yaml.dump(stacks, f)

        stack_template = {
            "Resources": {
                "MyBucket": {
                    "Type": "AWS::S3::Bucket",
                    "Properties": {"BucketName": "my-bucket"},
                }
            }
        }

        stack_template_file = envdir / "test_stack.yaml"

        with open(stack_template_file, "w") as f:
            yaml.dump(stack_template, f)

        # print the content of the directory
        for path in tempdir.rglob("*"):
            _logger.info(f"Path: {path}")

        config = yaml.safe_load(open(stacks_file))
        do_dump_graph(config, stacks_file.as_posix())


def test_invoke_read_timeout_is_not_replayed():
    client = MagicMock()
    client.exceptions.TooManyRequestsException = type("Throttled", (Exception,), {})
    client.invoke.side_effect = botocore.exceptions.ReadTimeoutError(
        endpoint_url="https://lambda.test", error="timeout"
    )
    with patch("deploy_with_lambda_call.time.sleep") as sleep:
        with pytest.raises(RuntimeError, match="Not invoking it again"):
            invoke_lambda_with_backoff(client, "deployer", {}, info="test-stack")
    client.invoke.assert_called_once()
    sleep.assert_not_called()


def test_invoke_throttling_is_safe_to_retry():
    import io

    client = MagicMock()
    error = type("Throttled", (Exception,), {})
    client.exceptions.TooManyRequestsException = error
    body = io.BytesIO(b'[{"stack_name":"test-stack","status":"success"}]')
    client.invoke.side_effect = [error(), {"Payload": body}]
    with (
        patch("deploy_with_lambda_call.time.sleep"),
        patch("deploy_with_lambda_call.random.uniform", return_value=0),
    ):
        result = invoke_lambda_with_backoff(client, "deployer", {})
    assert result["Payload"][0]["status"] == "success"
    assert client.invoke.call_count == 2
    assert body.closed


def test_partial_response_timeout_is_not_replayed_and_closes_stream():
    client = MagicMock()
    client.exceptions.TooManyRequestsException = type("Throttled", (Exception,), {})
    body = MagicMock()
    body.read.side_effect = botocore.exceptions.ReadTimeoutError(
        endpoint_url="https://lambda.test", error="timeout"
    )
    client.invoke.return_value = {"Payload": body}
    with pytest.raises(RuntimeError, match="result is unknown"):
        invoke_lambda_with_backoff(client, "deployer", {})
    client.invoke.assert_called_once()
    body.close.assert_called_once()


def test_validate_deployment_response_success():
    result = validate_deployment_response(
        {"Payload": [{"stack_name": "test-stack", "status": "success"}]},
        "test-stack",
    )

    assert result == {"stack_name": "test-stack", "status": "success"}


@pytest.mark.parametrize(
    ("response", "expected_message"),
    [
        (
            {
                "FunctionError": "Unhandled",
                "Payload": {"errorMessage": "handler crashed"},
            },
            "Deployment Lambda failed for stack test-stack",
        ),
        ({"Payload": "not json"}, "expected a non-empty list"),
        ({"Payload": []}, "expected a non-empty list"),
        (
            {"Payload": [{"stack_name": "other-stack", "status": "success"}]},
            "did not return a result for stack test-stack",
        ),
        (
            {
                "Payload": [
                    {
                        "stack_name": "test-stack",
                        "status": "error",
                        "error": "Template validation failed",
                    }
                ]
            },
            "Deployment failed for stack test-stack: Template validation failed",
        ),
    ],
)
def test_validate_deployment_response_rejects_failed_or_malformed_payloads(
    response, expected_message
):
    with pytest.raises((RuntimeError, ValueError), match=expected_message):
        validate_deployment_response(response, "test-stack")


def test_deploy_stack_rejects_error_before_waiting_for_stack_stability():
    lambda_client = MagicMock()
    lambda_client.exceptions = MagicMock()
    lambda_client.exceptions.TooManyRequestsException = type(
        "TooManyRequestsException", (Exception,), {}
    )
    payload = MagicMock()
    payload.read.return_value = (
        b'[{"stack_name": "test-stack", "status": "error", '
        b'"error": "Template validation failed"}]'
    )
    lambda_client.invoke.return_value = {"Payload": payload}
    message_spec = {
        "message": {"stack_name": "test-stack"},
        "message_nr": 0,
        "total_messages": 1,
    }

    with patch("deploy_with_lambda_call.wait_for_stack_stable_state") as wait_mock:
        with pytest.raises(RuntimeError, match="Template validation failed"):
            deploy_stack(lambda_client, "deployer", message_spec)

    wait_mock.assert_not_called()


def test_deploy_stops_before_dependent_generation_after_error():
    failed = {
        "message": {"stack_name": "base-stack"},
        "stack": {"template_file": "base.yaml"},
    }
    dependent = {
        "message": {"stack_name": "dependent-stack"},
        "stack": {"template_file": "dependent.yaml"},
    }
    dependency_graph = nx.DiGraph()
    dependency_graph.add_edge("dependent-stack", "base-stack")

    with (
        patch("deploy_with_lambda_call.boto3.client"),
        patch(
            "deploy_with_lambda_call.prepare_messages",
            return_value=([[failed], [dependent]], dependency_graph),
        ),
        patch(
            "deploy_with_lambda_call.deploy_stack",
            side_effect=RuntimeError("Template validation failed"),
        ) as deploy_stack_mock,
    ):
        with pytest.raises(
            ValueError, match="dependencies have not been successfully deployed"
        ):
            deploy("deployer", {}, "unused.yaml")

    assert deploy_stack_mock.call_count == 1


def test_resolve_version_with_hash_support():
    """Test the hash-based version resolution functionality."""

    # Test traditional repo-wide version
    repo_versions = {"poemAI-ch/poemai-lambdas": "abcdef1234567890"}
    result = resolve_version_with_hash_support(
        "poemAI-ch/poemai-lambdas", repo_versions, "SomeVersion"
    )
    assert result == "abcdef1"

    # Test individual lambda version with new full format (repo#lambda_name)
    repo_versions = {
        "poemAI-ch/poemai-lambdas#bot_admin": "1234567890abcdef",
        "poemAI-ch/poemai-lambdas#assistant_api": "fedcba0987654321",
    }
    result = resolve_version_with_hash_support(
        "poemAI-ch/poemai-lambdas#bot_admin", repo_versions, "BotAdminLambdaVersion"
    )
    assert result == "1234567890abcdef"

    result = resolve_version_with_hash_support(
        "poemAI-ch/poemai-lambdas#assistant_api",
        repo_versions,
        "AssistantAPILambdaVersion",
    )
    assert result == "fedcba0987654321"

    # Test backward compatibility with old format (lambda names without repo prefix)
    repo_versions = {
        "bot_admin": "1234567890abcdef",
        "assistant_api": "fedcba0987654321",
    }
    result = resolve_version_with_hash_support(
        "poemAI-ch/poemai-lambdas#bot_admin", repo_versions, "BotAdminLambdaVersion"
    )
    assert result == "1234567890abcdef"

    result = resolve_version_with_hash_support(
        "poemAI-ch/poemai-lambdas#assistant_api",
        repo_versions,
        "AssistantAPILambdaVersion",
    )
    assert result == "fedcba0987654321"

    # Test mixed scenario (both repo-wide and individual versions)
    repo_versions = {
        "poemAI-ch/poemai-lambdas": "abcdef1234567890",
        "poemAI-ch/poemai-lambdas#bot_admin": "1234567890abcdef",
    }
    # Should use repo-wide version when no hash syntax
    result = resolve_version_with_hash_support(
        "poemAI-ch/poemai-lambdas", repo_versions, "SomeVersion"
    )
    assert result == "abcdef1"

    # Should use individual version when specified with hash syntax (new format takes precedence)
    result = resolve_version_with_hash_support(
        "poemAI-ch/poemai-lambdas#bot_admin", repo_versions, "BotAdminLambdaVersion"
    )
    assert result == "1234567890abcdef"

    # Test precedence: new format should take precedence over old format
    repo_versions = {
        "poemAI-ch/poemai-lambdas#bot_admin": "new_format_hash",
        "bot_admin": "old_format_hash",
    }
    result = resolve_version_with_hash_support(
        "poemAI-ch/poemai-lambdas#bot_admin", repo_versions, "BotAdminLambdaVersion"
    )
    assert result == "new_format_hash"

    # Test missing version
    result = resolve_version_with_hash_support(
        "poemAI-ch/poemai-lambdas#nonexistent_lambda",
        repo_versions,
        "NonExistentVersion",
    )
    assert result is None

    result = resolve_version_with_hash_support(
        "poemAI-ch/nonexistent-repo", repo_versions, "SomeVersion"
    )
    assert result is None


def test_deploy_uses_cloudfront_specific_stable_state_timeout(tmpdir):
    from deploy_with_lambda_call import (
        DEFAULT_CLOUDFRONT_STACK_STABLE_STATE_TIMEOUT_SECONDS,
    )

    tempdir = Path(tmpdir)
    environment = "devops"
    envdir = tempdir / environment
    envdir.mkdir(parents=True, exist_ok=True)

    stacks = {
        "environment": environment,
        "stacks": [{"stack_name": "test-cloudfront-stack"}],
    }
    stacks_file = envdir / "stacks.yaml"
    with open(stacks_file, "w") as f:
        yaml.dump(stacks, f)

    stack_template = {
        "Resources": {
            "Distribution": {"Type": "AWS::CloudFront::Distribution", "Properties": {}}
        }
    }
    stack_template_file = envdir / "test_cloudfront_stack.yaml"
    with open(stack_template_file, "w") as f:
        yaml.dump(stack_template, f)

    with (
        patch("deploy_with_lambda_call.boto3") as boto3_mock,
        patch("deploy_with_lambda_call.wait_for_stack_stable_state") as mock_wait,
    ):
        lambda_client_mock = MagicMock()
        boto3_mock.client.return_value = lambda_client_mock

        lambda_client_mock.exceptions = MagicMock()

        class TooManyRequestsException(Exception):
            pass

        lambda_client_mock.exceptions.TooManyRequestsException = (
            TooManyRequestsException
        )

        payload_mock = MagicMock()
        payload_mock.read.return_value = (
            b'[{"stack_name": "test-cloudfront-stack-devops", "status": "success"}]'
        )
        lambda_client_mock.invoke.return_value = {"Payload": payload_mock}
        mock_wait.return_value = "UPDATE_COMPLETE"

        config = yaml.safe_load(open(stacks_file))
        deploy("test-lambda", config, stacks_file.as_posix())

        assert mock_wait.call_args.kwargs["timeout_seconds"] == (
            DEFAULT_CLOUDFRONT_STACK_STABLE_STATE_TIMEOUT_SECONDS
        )


def test_deploy_uses_explicit_stable_state_timeout_override(tmpdir):
    tempdir = Path(tmpdir)
    environment = "devops"
    envdir = tempdir / environment
    envdir.mkdir(parents=True, exist_ok=True)

    stacks = {
        "environment": environment,
        "stacks": [
            {
                "stack_name": "test-stack",
                "stable_state_timeout_seconds": 420,
            }
        ],
    }
    stacks_file = envdir / "stacks.yaml"
    with open(stacks_file, "w") as f:
        yaml.dump(stacks, f)

    stack_template = {
        "Resources": {
            "Bucket": {"Type": "AWS::S3::Bucket", "Properties": {"BucketName": "x"}}
        }
    }
    stack_template_file = envdir / "test_stack.yaml"
    with open(stack_template_file, "w") as f:
        yaml.dump(stack_template, f)

    with (
        patch("deploy_with_lambda_call.boto3") as boto3_mock,
        patch("deploy_with_lambda_call.wait_for_stack_stable_state") as mock_wait,
    ):
        lambda_client_mock = MagicMock()
        boto3_mock.client.return_value = lambda_client_mock

        lambda_client_mock.exceptions = MagicMock()

        class TooManyRequestsException(Exception):
            pass

        lambda_client_mock.exceptions.TooManyRequestsException = (
            TooManyRequestsException
        )

        payload_mock = MagicMock()
        payload_mock.read.return_value = (
            b'[{"stack_name": "test-stack-devops", "status": "success"}]'
        )
        lambda_client_mock.invoke.return_value = {"Payload": payload_mock}
        mock_wait.return_value = "CREATE_COMPLETE"

        config = yaml.safe_load(open(stacks_file))
        deploy("test-lambda", config, stacks_file.as_posix())

        assert mock_wait.call_args.kwargs["timeout_seconds"] == 420


def test_compare_stack_names():
    """Test the stack name comparison function."""
    from deploy_with_lambda_call import compare_stack_names

    # Test exact match
    assert compare_stack_names("stack-two", "stack-two") == True

    # Test with environment suffix
    assert compare_stack_names("stack-two-development", "stack-two") == True
    assert compare_stack_names("stack-two", "stack-two-development") == True
    assert compare_stack_names("stack-two-development", "stack-two-development") == True

    # Test non-match
    assert compare_stack_names("stack-one", "stack-two") == False
    assert compare_stack_names("stack-one-development", "stack-two") == False


def test_stack_filtering_single_stack(tmpdir, caplog):
    """Test that single stack filtering works correctly."""
    tempdir = Path(tmpdir)
    environment = "development"  # Use valid environment from ENVIRONMENT_PRIORITY
    envdir = tempdir / environment

    envdir.mkdir(parents=True, exist_ok=True)

    # Create a simple stacks configuration with multiple stacks
    stacks = {
        "environment": environment,
        "globals": {"SomeGlobal": "test-value"},
        "stacks": [
            {
                "stack_name": "stack-one",
                "template_file": "stack_one.yaml",
                "parameters": {"Environment": {"$ref": "Environment"}},
            },
            {
                "stack_name": "stack-two",
                "template_file": "stack_two.yaml",
                "parameters": {"Environment": {"$ref": "Environment"}},
            },
            {
                "stack_name": "stack-three",
                "template_file": "stack_three.yaml",
                "parameters": {"Environment": {"$ref": "Environment"}},
            },
        ],
    }
    stacks_file = envdir / "stacks.yaml"
    with open(stacks_file, "w") as f:
        yaml.dump(stacks, f)

    # Create simple template files
    for stack_name in ["stack_one", "stack_two", "stack_three"]:
        stack_template = {
            "AWSTemplateFormatVersion": "2010-09-09",
            "Parameters": {"Environment": {"Type": "String"}},
            "Resources": {
                "TestResource": {
                    "Type": "AWS::S3::Bucket",
                    "Properties": {"BucketName": f"{stack_name}-bucket"},
                }
            },
        }

        stack_template_file = envdir / f"{stack_name}.yaml"
        with open(stack_template_file, "w") as f:
            yaml.dump(stack_template, f)

    config = yaml.safe_load(open(stacks_file))

    # Test filtering for a specific stack
    with caplog.at_level(logging.DEBUG):  # Use DEBUG to see the filtering logs
        do_dump(
            config,
            stacks_file.as_posix(),
            environment,
            verbose=False,
            stack_name="stack-two",
        )

    # Check that only one stack was processed
    summary_logs = [
        record.message
        for record in caplog.records
        if "Summary: Successfully processed" in record.message
    ]
    assert len(summary_logs) == 1
    assert "1/1 templates" in summary_logs[0]

    # Check that the correct stack was processed
    stack_logs = [
        record.message
        for record in caplog.records
        if "✓" in record.message and "stack-two-development" in record.message
    ]
    assert len(stack_logs) == 1

    # Ensure other stacks were NOT processed
    other_stack_logs = [
        record.message
        for record in caplog.records
        if "✓" in record.message
        and (
            "stack-one-development" in record.message
            or "stack-three-development" in record.message
        )
    ]

    # Check that only one stack was processed
    summary_logs = [
        record.message
        for record in caplog.records
        if "Summary: Successfully processed" in record.message
    ]
    assert len(summary_logs) == 1
    assert "1/1 templates" in summary_logs[0]

    # Check that the correct stack was processed
    stack_logs = [
        record.message
        for record in caplog.records
        if "✓" in record.message and "stack-two-development" in record.message
    ]
    assert len(stack_logs) == 1

    # Ensure other stacks were NOT processed
    other_stack_logs = [
        record.message
        for record in caplog.records
        if "✓" in record.message
        and (
            "stack-one-development" in record.message
            or "stack-three-development" in record.message
        )
    ]
    assert len(other_stack_logs) == 0


def test_stack_filtering_all_stacks(tmpdir, caplog):
    """Test that without stack filtering, all stacks are processed."""
    tempdir = Path(tmpdir)
    environment = "development"  # Use valid environment from ENVIRONMENT_PRIORITY
    envdir = tempdir / environment

    envdir.mkdir(parents=True, exist_ok=True)

    # Create a simple stacks configuration with multiple stacks
    stacks = {
        "environment": environment,
        "globals": {"SomeGlobal": "test-value"},
        "stacks": [
            {
                "stack_name": "stack-alpha",
                "template_file": "stack_alpha.yaml",
                "parameters": {"Environment": {"$ref": "Environment"}},
            },
            {
                "stack_name": "stack-beta",
                "template_file": "stack_beta.yaml",
                "parameters": {"Environment": {"$ref": "Environment"}},
            },
        ],
    }
    stacks_file = envdir / "stacks.yaml"
    with open(stacks_file, "w") as f:
        yaml.dump(stacks, f)

    # Create simple template files
    for stack_name in ["stack_alpha", "stack_beta"]:
        stack_template = {
            "AWSTemplateFormatVersion": "2010-09-09",
            "Parameters": {"Environment": {"Type": "String"}},
            "Resources": {
                "TestResource": {
                    "Type": "AWS::S3::Bucket",
                    "Properties": {"BucketName": f"{stack_name}-bucket"},
                }
            },
        }

        stack_template_file = envdir / f"{stack_name}.yaml"
        with open(stack_template_file, "w") as f:
            yaml.dump(stack_template, f)

    config = yaml.safe_load(open(stacks_file))

    # Test without filtering (should process all stacks)
    with caplog.at_level(logging.INFO):
        do_dump(
            config, stacks_file.as_posix(), environment, verbose=False, stack_name=None
        )

    # Check that both stacks were processed
    summary_logs = [
        record.message
        for record in caplog.records
        if "Summary: Successfully processed" in record.message
    ]
    assert len(summary_logs) == 1
    assert "2/2 templates" in summary_logs[0]

    # Check that both stacks were processed
    alpha_logs = [
        record.message
        for record in caplog.records
        if "✓" in record.message and "stack-alpha-development" in record.message
    ]
    beta_logs = [
        record.message
        for record in caplog.records
        if "✓" in record.message and "stack-beta-development" in record.message
    ]
    assert len(alpha_logs) == 1
    assert len(beta_logs) == 1


def test_stack_filtering_nonexistent_stack(tmpdir, caplog):
    """Test that filtering for a nonexistent stack shows helpful error message."""
    import pytest

    tempdir = Path(tmpdir)
    environment = "development"  # Use valid environment from ENVIRONMENT_PRIORITY
    envdir = tempdir / environment

    envdir.mkdir(parents=True, exist_ok=True)

    # Create a simple stacks configuration
    stacks = {
        "environment": environment,
        "globals": {},
        "stacks": [
            {
                "stack_name": "real-stack",
                "template_file": "real_stack.yaml",
                "parameters": {"Environment": {"$ref": "Environment"}},
            }
        ],
    }
    stacks_file = envdir / "stacks.yaml"
    with open(stacks_file, "w") as f:
        yaml.dump(stacks, f)

    # Create template file
    stack_template = {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Parameters": {"Environment": {"Type": "String"}},
        "Resources": {
            "TestResource": {
                "Type": "AWS::S3::Bucket",
                "Properties": {"BucketName": "real-stack-bucket"},
            }
        },
    }

    stack_template_file = envdir / "real_stack.yaml"
    with open(stack_template_file, "w") as f:
        yaml.dump(stack_template, f)

    config = yaml.safe_load(open(stacks_file))

    # Test filtering for a nonexistent stack should raise SystemExit
    with caplog.at_level(logging.ERROR):
        with pytest.raises(SystemExit) as exc_info:
            do_dump(
                config,
                stacks_file.as_posix(),
                environment,
                verbose=False,
                stack_name="nonexistent-stack",
            )

    # Check that it exits with code 1
    assert exc_info.value.code == 1

    # Check that helpful error messages were logged
    error_logs = [
        record.message for record in caplog.records if record.levelname == "ERROR"
    ]
    assert any("does not match any available stacks" in msg for msg in error_logs)
    assert any("real-stack" in msg for msg in error_logs)
    assert any("real-stack-development" in msg for msg in error_logs)


def test_stack_filtering_both_name_formats(tmpdir, caplog):
    """Test that both full stack names and base names work for filtering."""
    tempdir = Path(tmpdir)
    environment = "development"
    envdir = tempdir / environment

    envdir.mkdir(parents=True, exist_ok=True)

    # Create a simple stacks configuration
    stacks = {
        "environment": environment,
        "globals": {},
        "stacks": [
            {
                "stack_name": "test-stack-alpha",
                "template_file": "test_stack_alpha.yaml",
                "parameters": {"Environment": {"$ref": "Environment"}},
            },
            {
                "stack_name": "test-stack-beta",
                "template_file": "test_stack_beta.yaml",
                "parameters": {"Environment": {"$ref": "Environment"}},
            },
        ],
    }
    stacks_file = envdir / "stacks.yaml"
    with open(stacks_file, "w") as f:
        yaml.dump(stacks, f)

    # Create template files
    for stack_name in ["test_stack_alpha", "test_stack_beta"]:
        stack_template = {
            "AWSTemplateFormatVersion": "2010-09-09",
            "Parameters": {"Environment": {"Type": "String"}},
            "Resources": {
                "TestResource": {
                    "Type": "AWS::S3::Bucket",
                    "Properties": {"BucketName": f"{stack_name}-bucket"},
                }
            },
        }

        stack_template_file = envdir / f"{stack_name}.yaml"
        with open(stack_template_file, "w") as f:
            yaml.dump(stack_template, f)

    config = yaml.safe_load(open(stacks_file))

    # Test 1: Filter using base stack name (without environment suffix)
    caplog.clear()
    config1 = yaml.safe_load(open(stacks_file))  # Fresh config for each test
    with caplog.at_level(logging.INFO):
        do_dump(
            config1,
            stacks_file.as_posix(),
            environment,
            verbose=False,
            stack_name="test-stack-alpha",
        )

    summary_logs = [
        record.message
        for record in caplog.records
        if "Summary: Successfully processed" in record.message
    ]
    assert len(summary_logs) == 1
    assert "1/1 templates" in summary_logs[0]

    # Test 2: Filter using full stack name (with environment suffix)
    caplog.clear()
    config2 = yaml.safe_load(open(stacks_file))  # Fresh config for each test
    with caplog.at_level(logging.INFO):
        do_dump(
            config2,
            stacks_file.as_posix(),
            environment,
            verbose=False,
            stack_name="test-stack-beta-development",
        )

    summary_logs = [
        record.message
        for record in caplog.records
        if "Summary: Successfully processed" in record.message
    ]
    assert len(summary_logs) == 1
    assert "1/1 templates" in summary_logs[0]


def test_override_globals_file_functionality(tmpdir, caplog):
    """Test the --override-globals-file functionality."""
    tempdir = Path(tmpdir)
    environment = "development"
    envdir = tempdir / environment

    envdir.mkdir(parents=True, exist_ok=True)

    # Create a simple stacks configuration with a global variable
    stacks = {
        "environment": environment,
        "globals": {
            "TestVersion": "default-version-123",
            "Environment": environment,
        },
        "stacks": [
            {
                "stack_name": "test-stack",
                "template_file": "test_stack.yaml",
                "parameters": {
                    "Environment": {"$ref": "Environment"},
                    "Version": {"$ref": "TestVersion"},
                },
            }
        ],
    }
    stacks_file = envdir / "stacks.yaml"
    with open(stacks_file, "w") as f:
        yaml.dump(stacks, f)

    # Create a globals override file
    override_globals_file = tempdir / "override_globals.txt"
    with open(override_globals_file, "w") as f:
        f.write("TestVersion=overridden-version-456\n")
        f.write("AnotherVar=additional-value\n")

    # Create template file
    stack_template = {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Parameters": {
            "Environment": {"Type": "String"},
            "Version": {"Type": "String"},
        },
        "Resources": {
            "TestResource": {
                "Type": "AWS::S3::Bucket",
                "Properties": {"BucketName": {"Fn::Sub": "test-bucket-${Version}"}},
            }
        },
    }

    stack_template_file = envdir / "test_stack.yaml"
    with open(stack_template_file, "w") as f:
        yaml.dump(stack_template, f)

    config = yaml.safe_load(open(stacks_file))

    # Test with override globals file
    from deploy_with_lambda_call import prepare_messages

    # Mock the override globals file loading by patching the load function
    with patch("deploy_with_lambda_call.load_globals_from_file") as mock_load:
        mock_load.return_value = {
            "TestVersion": "overridden-version-456",
            "AnotherVar": "additional-value",
        }

        with caplog.at_level(logging.DEBUG):
            # This should use the overridden values
            message_generations, dependency_graph = prepare_messages(
                config, stacks_file.as_posix()
            )

        # Verify that load_globals_from_file was called
        mock_load.assert_called()

        # Check that the overridden version is used in the generated message
        messages = [msg for generation in message_generations for msg in generation]
        assert len(messages) == 1

        # The Version parameter should have the overridden value
        assert (
            messages[0]["message"]["parameters"]["Version"] == "overridden-version-456"
        )


def test_load_globals_from_file_functionality(tmpdir):
    """Test the load_globals_from_file function directly."""
    from deploy_with_lambda_call import load_globals_from_file

    tempdir = Path(tmpdir)

    # Create a globals file with different formats
    globals_file = tempdir / "test_globals.txt"
    with open(globals_file, "w") as f:
        f.write("# This is a comment\n")
        f.write("simple_var=simple_value\n")
        f.write("version_var=abc123def456\n")
        f.write("  spaced_var  =  spaced_value  \n")  # Test whitespace handling
        f.write("\n")  # Empty line
        f.write("equals_in_value=key=value=pair\n")  # Multiple equals signs

    # Test loading the file
    result = load_globals_from_file(globals_file.as_posix())

    expected = {
        "simple_var": "simple_value",
        "version_var": "abc123def456",
        "spaced_var": "spaced_value",
        "equals_in_value": "key=value=pair",
    }

    assert result == expected

    # Test with non-existent file
    result = load_globals_from_file("non_existent_file.txt")
    assert result == {}


def test_override_globals_file_functionality(tmpdir, caplog):
    """Test that --override-globals-file parameter works correctly."""
    from deploy_with_lambda_call import load_config, prepare_messages

    tempdir = Path(tmpdir)
    environment = "development"
    envdir = tempdir / environment

    envdir.mkdir(parents=True, exist_ok=True)

    # Create a basic stacks configuration with version variables
    stacks = {
        "environment": environment,
        "globals": {
            "TestLambdaVersion": {"$version": "poemAI-ch/test-repo#test_lambda"},
            "AnotherVersion": "default-version",
        },
        "stacks": [
            {
                "stack_name": "test-stack",
                "template_file": "test_stack.yaml",
                "parameters": {
                    "Environment": {"$ref": "Environment"},
                    "LambdaS3Key": {
                        "$sub": "lambdas/test_lambda/${TestLambdaVersion}/test_lambda.zip"
                    },
                    "AnotherParam": {"$ref": "AnotherVersion"},
                },
            }
        ],
    }
    stacks_file = envdir / "stacks.yaml"
    with open(stacks_file, "w") as f:
        yaml.dump(stacks, f)

    # Create a template file
    stack_template = {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Parameters": {
            "Environment": {"Type": "String"},
            "LambdaS3Key": {"Type": "String"},
            "AnotherParam": {"Type": "String"},
        },
        "Resources": {
            "TestResource": {
                "Type": "AWS::S3::Bucket",
                "Properties": {"BucketName": "test-bucket"},
            }
        },
    }

    stack_template_file = envdir / "test_stack.yaml"
    with open(stack_template_file, "w") as f:
        yaml.dump(stack_template, f)

    # Create a versions file (like .poemai-upstream-versions.yaml)
    versions_file = tempdir / "versions.yaml"
    versions_data = {"versions": {"poemAI-ch/test-repo#test_lambda": "abcdef123456"}}
    with open(versions_file, "w") as f:
        yaml.dump(versions_data, f)

    # Create an override globals file (like devops_lambda_versions.txt)
    override_globals_file = tempdir / "override_globals.txt"
    with open(override_globals_file, "w") as f:
        f.write("TestLambdaVersion=override123456\n")
        f.write("AnotherVersion=overridden-value\n")

    # Test 1: Load config without override file (should use version from versions.yaml)
    config = load_config(str(stacks_file))
    config["repo_versions_file"] = (
        "../versions.yaml"  # Relative to the stacks.yaml file
    )

    message_generations, dependency_graph = prepare_messages(config, str(stacks_file))
    messages = [msg for generation in message_generations for msg in generation]

    # Should use version from versions.yaml
    test_message = next(
        msg
        for msg in messages
        if msg["message"]["stack_name"] == "test-stack-development"
    )
    assert (
        "lambdas/test_lambda/abcdef123456/test_lambda.zip"
        in test_message["message"]["parameters"]["LambdaS3Key"]
    )
    assert test_message["message"]["parameters"]["AnotherParam"] == "default-version"

    # Test 2: Test with override globals file using the correct parameter name
    import argparse
    import sys
    from io import StringIO
    from unittest.mock import patch

    # Mock sys.argv to include the override globals file parameter
    test_args = [
        "deploy_with_lambda_call.py",
        "dump",
        str(stacks_file),
        "--override-globals-file",
        str(override_globals_file),
    ]

    # Capture stdout to check for override messages
    captured_output = StringIO()

    with (
        patch.object(sys, "argv", test_args),
        patch.object(sys, "stdout", captured_output),
    ):
        from deploy_with_lambda_call import main

        # Capture the output to verify override worked
        with caplog.at_level(logging.INFO):
            try:
                main()
            except SystemExit:
                pass  # main() calls sys.exit(), which is normal

    # Check captured output for override messages
    output = captured_output.getvalue()

    # The override should result in TestLambdaVersion being "override123456"
    assert "Using override global TestLambdaVersion: override123456" in output
    assert "Using override global AnotherVersion: overridden-value" in output


def test_deploy_fails_with_missing_dependencies(tmpdir):
    """Test that deployment fails hard when dependencies are missing."""
    import sys
    import time

    tempdir = Path(tmpdir)
    environment = "development"
    envdir = tempdir / environment

    envdir.mkdir(parents=True, exist_ok=True)

    with patch("deploy_with_lambda_call.boto3") as boto3_mock:
        lambda_client_mock = MagicMock()
        cf_client_mock = MagicMock()

        # Mock boto3 client creation
        def client_side_effect(service_name, *args, **kwargs):
            if service_name == "lambda":
                return lambda_client_mock
            elif service_name == "cloudformation":
                return cf_client_mock
            return MagicMock()

        boto3_mock.client.side_effect = client_side_effect

        # Set up lambda client mock
        lambda_client_mock.exceptions = MagicMock()

        class TooManyRequestsException(Exception):
            pass

        lambda_client_mock.exceptions.TooManyRequestsException = (
            TooManyRequestsException
        )

        # Mock successful lambda response for stack-a
        payload_content = '[{"stack_name": "stack-a-development", "status": "success"}]'
        payload_stream = BytesIO(payload_content.encode("utf-8"))
        payload_mock = MagicMock()
        payload_mock.read.return_value = payload_stream.read()
        lambda_client_mock.invoke.return_value = {"Payload": payload_mock}

        # Mock CloudFormation to report success for deployed stacks
        cf_client_mock.describe_stacks.return_value = {
            "Stacks": [{"StackStatus": "CREATE_COMPLETE"}]
        }

        # Create stacks configuration with dependencies
        # stack-b depends on stack-a, stack-c depends on stack-b
        stacks = {
            "environment": environment,
            "globals": {},
            "stacks": [
                {
                    "stack_name": "stack-a",
                    "template_file": "stack_a.yaml",
                    "parameters": {"Environment": {"$ref": "Environment"}},
                },
                {
                    "stack_name": "stack-b",
                    "template_file": "stack_b.yaml",
                    "parameters": {"Environment": {"$ref": "Environment"}},
                    "dependencies": ["stack-a"],
                },
                {
                    "stack_name": "stack-c",
                    "template_file": "stack_c.yaml",
                    "parameters": {"Environment": {"$ref": "Environment"}},
                    "dependencies": ["stack-b"],
                },
            ],
        }
        stacks_file = envdir / "stacks.yaml"
        with open(stacks_file, "w") as f:
            yaml.dump(stacks, f)

        # Create template files for all stacks
        for stack_name in ["stack_a", "stack_b", "stack_c"]:
            stack_template = {
                "AWSTemplateFormatVersion": "2010-09-09",
                "Parameters": {"Environment": {"Type": "String"}},
                "Resources": {
                    "TestResource": {
                        "Type": "AWS::S3::Bucket",
                        "Properties": {"BucketName": f"{stack_name}-bucket"},
                    }
                },
            }

            stack_template_file = envdir / f"{stack_name}.yaml"
            with open(stack_template_file, "w") as f:
                yaml.dump(stack_template, f)

        # Mock a scenario where stack-a fails to deploy by making lambda throw an exception for stack-a
        def mock_invoke_side_effect(*args, **kwargs):
            payload = kwargs.get("Payload", "")
            if "stack-a-development" in payload:
                # Simulate failure for stack-a
                raise Exception("Simulated deployment failure for stack-a")
            else:
                # For other stacks, return success
                payload_content = (
                    '[{"stack_name": "stack-b-development", "status": "success"}]'
                )
                payload_stream = BytesIO(payload_content.encode("utf-8"))
                payload_mock = MagicMock()
                payload_mock.read.return_value = payload_stream.read()
                return {"Payload": payload_mock}

        lambda_client_mock.invoke.side_effect = mock_invoke_side_effect

        config = yaml.safe_load(open(stacks_file))

        # Test that deployment fails when stack-a fails and stack-b/c can't proceed
        with pytest.raises(ValueError) as exc_info:
            deploy(
                "test-lambda-function", config, stacks_file.as_posix(), stack_name=None
            )

        # The error should mention failed dependencies
        error_message = str(exc_info.value)
        assert (
            "Cannot deploy" in error_message
            and "dependencies have not been successfully deployed" in error_message
        )

        # Should specifically mention the missing dependency
        assert "stack-a-development" in error_message


def test_empty_template_file_handling(tmpdir):
    """Test that empty or invalid template files are handled gracefully."""
    tempdir = Path(tmpdir)
    environment = "development"
    envdir = tempdir / environment

    envdir.mkdir(parents=True, exist_ok=True)

    # Create stacks configuration
    stacks = {
        "environment": environment,
        "globals": {},
        "stacks": [
            {
                "stack_name": "empty-template-stack",
                "template_file": "empty_template.yaml",
                "parameters": {"Environment": {"$ref": "Environment"}},
            },
            {
                "stack_name": "comments-only-stack",
                "template_file": "comments_only_template.yaml",
                "parameters": {"Environment": {"$ref": "Environment"}},
            },
            {
                "stack_name": "whitespace-only-stack",
                "template_file": "whitespace_only_template.yaml",
                "parameters": {"Environment": {"$ref": "Environment"}},
            },
        ],
    }
    stacks_file = envdir / "stacks.yaml"
    with open(stacks_file, "w") as f:
        yaml.dump(stacks, f)

    # Create an empty template file
    empty_template_file = envdir / "empty_template.yaml"
    with open(empty_template_file, "w") as f:
        f.write("")  # Completely empty

    # Create a template file with only comments
    comments_only_template_file = envdir / "comments_only_template.yaml"
    with open(comments_only_template_file, "w") as f:
        f.write("# This is just a comment\n")
        f.write("# Another comment\n")

    # Create a template file with only whitespace
    whitespace_only_template_file = envdir / "whitespace_only_template.yaml"
    with open(whitespace_only_template_file, "w") as f:
        f.write("   \n")  # Just spaces and newlines
        f.write("\t\n")  # Tab and newline
        f.write("\n")  # Just newline

    config = yaml.safe_load(open(stacks_file))

    # Test that preparing messages with empty template fails gracefully
    from deploy_with_lambda_call import prepare_messages

    # Should raise a clear error message about the empty template
    with pytest.raises(ValueError) as exc_info:
        prepare_messages(config, stacks_file.as_posix())

    error_message = str(exc_info.value)
    # The error should mention that the template file is empty or invalid
    assert "empty" in error_message.lower() or "invalid" in error_message.lower()
    # Should mention the specific file that has the issue
    assert (
        "empty_template.yaml" in error_message
        or "comments_only_template.yaml" in error_message
        or "whitespace_only_template.yaml" in error_message
    )


def test_dependency_on_disabled_stack_fails(tmpdir):
    """Test that depending on a disabled stack causes a validation error."""
    tempdir = Path(tmpdir)
    environment = "development"
    envdir = tempdir / environment

    envdir.mkdir(parents=True, exist_ok=True)

    # Create stacks configuration where stack-b depends on disabled stack-a
    stacks = {
        "environment": environment,
        "globals": {},
        "stacks": [
            {
                "stack_name": "stack-a",
                "template_file": "stack_a.yaml",
                "disabled": True,  # This stack is disabled
                "parameters": {"Environment": {"$ref": "Environment"}},
            },
            {
                "stack_name": "stack-b",
                "template_file": "stack_b.yaml",
                "dependencies": ["stack-a"],  # Depends on disabled stack
                "parameters": {"Environment": {"$ref": "Environment"}},
            },
        ],
    }
    stacks_file = envdir / "stacks.yaml"
    with open(stacks_file, "w") as f:
        yaml.dump(stacks, f)

    # Create template files (even though stack-a won't be processed due to being disabled)
    for stack_name in ["stack_a", "stack_b"]:
        stack_template = {
            "AWSTemplateFormatVersion": "2010-09-09",
            "Parameters": {"Environment": {"Type": "String"}},
            "Resources": {
                "TestResource": {
                    "Type": "AWS::S3::Bucket",
                    "Properties": {"BucketName": f"{stack_name}-bucket"},
                }
            },
        }

        stack_template_file = envdir / f"{stack_name}.yaml"
        with open(stack_template_file, "w") as f:
            yaml.dump(stack_template, f)

    config = yaml.safe_load(open(stacks_file))

    # Test that preparing messages with dependency on disabled stack fails
    from deploy_with_lambda_call import prepare_messages

    # Should raise a clear error message about depending on disabled stack
    with pytest.raises(ValueError) as exc_info:
        prepare_messages(config, stacks_file.as_posix())

    error_message = str(exc_info.value)
    # The error should mention the dependency on disabled stack
    assert "disabled" in error_message.lower()
    assert "stack-a" in error_message or "stack-a-development" in error_message


def test_disabled_stack_chain_is_allowed(tmpdir):
    """Test that a disabled stack can depend on another disabled stack without error."""
    tempdir = Path(tmpdir)
    environment = "development"
    envdir = tempdir / environment

    envdir.mkdir(parents=True, exist_ok=True)

    # Create stacks configuration with disabled chain:
    # stack-c (enabled) -> stack-b (disabled) -> stack-a (disabled)
    # Only stack-c depending on disabled stack-b should be an error
    stacks = {
        "environment": environment,
        "globals": {},
        "stacks": [
            {
                "stack_name": "stack-a",
                "template_file": "stack_a.yaml",
                "disabled": True,  # Disabled
                "parameters": {"Environment": {"$ref": "Environment"}},
            },
            {
                "stack_name": "stack-b",
                "template_file": "stack_b.yaml",
                "dependencies": [
                    "stack-a"
                ],  # Disabled depends on disabled - should be OK
                "disabled": True,  # Also disabled
                "parameters": {"Environment": {"$ref": "Environment"}},
            },
            {
                "stack_name": "stack-c",
                "template_file": "stack_c.yaml",
                "dependencies": [
                    "stack-b"
                ],  # Enabled depends on disabled - should be ERROR
                "disabled": False,  # Enabled
                "parameters": {"Environment": {"$ref": "Environment"}},
            },
        ],
    }
    stacks_file = envdir / "stacks.yaml"
    with open(stacks_file, "w") as f:
        yaml.dump(stacks, f)

    # Create template files
    for stack_name in ["stack_a", "stack_b", "stack_c"]:
        stack_template = {
            "AWSTemplateFormatVersion": "2010-09-09",
            "Parameters": {"Environment": {"Type": "String"}},
            "Resources": {
                "TestResource": {
                    "Type": "AWS::S3::Bucket",
                    "Properties": {"BucketName": f"{stack_name}-bucket"},
                }
            },
        }

        stack_template_file = envdir / f"{stack_name}.yaml"
        with open(stack_template_file, "w") as f:
            yaml.dump(stack_template, f)

    config = yaml.safe_load(open(stacks_file))

    # Test that preparing messages fails only because enabled stack-c depends on disabled stack-b
    # stack-b depending on disabled stack-a should be allowed since stack-b is also disabled
    from deploy_with_lambda_call import prepare_messages

    with pytest.raises(ValueError) as exc_info:
        prepare_messages(config, stacks_file.as_posix())

    error_message = str(exc_info.value)
    # Should complain about stack-c depending on disabled stack-b
    assert "stack-c-development" in error_message
    assert "stack-b-development" in error_message
    # Should NOT complain about stack-b depending on disabled stack-a (both disabled)
    assert "stack-a-development" not in error_message


def test_fully_disabled_chain_is_allowed(tmpdir):
    """Test that a fully disabled dependency chain works without errors."""
    tempdir = Path(tmpdir)
    environment = "development"
    envdir = tempdir / environment

    envdir.mkdir(parents=True, exist_ok=True)

    # Create stacks configuration where all stacks are disabled
    stacks = {
        "environment": environment,
        "globals": {},
        "stacks": [
            {
                "stack_name": "stack-a",
                "template_file": "stack_a.yaml",
                "disabled": True,
                "parameters": {"Environment": {"$ref": "Environment"}},
            },
            {
                "stack_name": "stack-b",
                "template_file": "stack_b.yaml",
                "dependencies": ["stack-a"],  # Disabled depends on disabled - OK
                "disabled": True,
                "parameters": {"Environment": {"$ref": "Environment"}},
            },
            {
                "stack_name": "stack-c",
                "template_file": "stack_c.yaml",
                "dependencies": ["stack-b"],  # Disabled depends on disabled - OK
                "disabled": True,
                "parameters": {"Environment": {"$ref": "Environment"}},
            },
        ],
    }
    stacks_file = envdir / "stacks.yaml"
    with open(stacks_file, "w") as f:
        yaml.dump(stacks, f)

    # Create template files
    for stack_name in ["stack_a", "stack_b", "stack_c"]:
        stack_template = {
            "AWSTemplateFormatVersion": "2010-09-09",
            "Parameters": {"Environment": {"Type": "String"}},
            "Resources": {
                "TestResource": {
                    "Type": "AWS::S3::Bucket",
                    "Properties": {"BucketName": f"{stack_name}-bucket"},
                }
            },
        }

        stack_template_file = envdir / f"{stack_name}.yaml"
        with open(stack_template_file, "w") as f:
            yaml.dump(stack_template, f)

    config = yaml.safe_load(open(stacks_file))

    # Test that preparing messages works fine when all stacks in chain are disabled
    from deploy_with_lambda_call import prepare_messages

    # Should NOT raise any error since all stacks are disabled
    try:
        message_generations, dependency_graph = prepare_messages(
            config, stacks_file.as_posix()
        )
        # Should succeed and return empty message generations since all stacks are disabled
        assert len(message_generations) == 0 or all(
            len(generation) == 0 for generation in message_generations
        )
    except ValueError:
        pytest.fail(
            "Should not raise ValueError when all stacks in dependency chain are disabled"
        )


def test_deploy_client_allows_long_invoke_without_automatic_replay():
    with (
        patch("deploy_with_lambda_call.boto3.client") as factory,
        patch(
            "deploy_with_lambda_call.prepare_messages", return_value=([], nx.DiGraph())
        ),
    ):
        deploy("deployer", {}, "unused.yaml")
    config = factory.call_args.kwargs["config"]
    assert config.read_timeout == 930
    assert config.retries["total_max_attempts"] == 1


def test_pending_operation_is_polled_without_reinvocation():
    import io

    client = MagicMock()
    client.exceptions.TooManyRequestsException = type("Throttled", (Exception,), {})
    client.invoke.return_value = {
        "Payload": io.BytesIO(
            b'[{"stack_name":"test-stack","status":"success","operation_pending":true}]'
        )
    }
    spec = {
        "message": {"stack_name": "test-stack"},
        "message_nr": 0,
        "total_messages": 1,
        "stack": {},
    }
    with patch(
        "deploy_with_lambda_call.wait_for_stack_stable_state",
        return_value="CREATE_COMPLETE",
    ) as waiter:
        deploy_stack(client, "deployer", spec)
    client.invoke.assert_called_once()
    waiter.assert_called_once()


def test_stack_polling_honours_elapsed_deadline():
    from deploy_with_lambda_call import wait_for_stack_stable_state

    client = MagicMock()
    client.describe_stacks.return_value = {
        "Stacks": [{"StackStatus": "CREATE_IN_PROGRESS"}]
    }
    with (
        patch("deploy_with_lambda_call.boto3.client", return_value=client),
        patch("deploy_with_lambda_call.time.monotonic", side_effect=[0, 0, 11, 11]),
        patch("deploy_with_lambda_call.time.sleep"),
    ):
        with pytest.raises(ValueError, match="never reached stable state"):
            wait_for_stack_stable_state(
                "test-stack", timeout_seconds=10, poll_interval_seconds=1
            )
    client.describe_stacks.assert_called_once()


def test_stack_polling_terminal_failure_does_not_invoke_again():
    import io

    client = MagicMock()
    client.exceptions.TooManyRequestsException = type("Throttled", (Exception,), {})
    client.invoke.return_value = {
        "Payload": io.BytesIO(
            b'[{"stack_name":"test-stack","status":"success","operation_pending":true}]'
        )
    }
    spec = {
        "message": {"stack_name": "test-stack"},
        "message_nr": 0,
        "total_messages": 1,
        "stack": {},
    }
    with patch(
        "deploy_with_lambda_call.wait_for_stack_stable_state",
        side_effect=ValueError("ROLLBACK_COMPLETE"),
    ):
        with pytest.raises(ValueError, match="ROLLBACK_COMPLETE"):
            deploy_stack(client, "deployer", spec)
    client.invoke.assert_called_once()


@pytest.fixture
def polling_clock(monkeypatch):
    import deploy_with_lambda_call as module

    clock = SimpleNamespace(now=0)
    clock.monotonic = lambda: clock.now
    clock.sleep = MagicMock(
        side_effect=lambda seconds: setattr(clock, "now", clock.now + seconds)
    )
    monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(module.random, "uniform", lambda low, high: high)
    return clock


def polling_error(code):
    return botocore.exceptions.ClientError(
        {"Error": {"Code": code, "Message": "Status read failed"}}, "DescribeStacks"
    )


@pytest.mark.parametrize(
    "code",
    [
        "Throttling",
        "ThrottlingException",
        "RequestLimitExceeded",
        "TooManyRequestsException",
    ],
)
def test_stack_polling_recovers_from_throttling_with_backoff(polling_clock, code):
    from deploy_with_lambda_call import wait_for_stack_stable_state

    client = MagicMock()
    client.describe_stacks.side_effect = [
        polling_error(code),
        polling_error(code),
        {"Stacks": [{"StackStatus": "UPDATE_COMPLETE"}]},
    ]
    with patch("deploy_with_lambda_call.boto3.client", return_value=client):
        assert (
            wait_for_stack_stable_state(
                "test-stack", timeout_seconds=10, poll_interval_seconds=10
            )
            == "UPDATE_COMPLETE"
        )
    assert client.describe_stacks.call_count == 3
    assert [c.args[0] for c in polling_clock.sleep.call_args_list] == [1, 2]


def test_persistent_throttling_is_capped_by_elapsed_deadline(polling_clock):
    from deploy_with_lambda_call import wait_for_stack_stable_state

    client = MagicMock()
    error = polling_error("Throttling")
    client.describe_stacks.side_effect = error
    with patch("deploy_with_lambda_call.boto3.client", return_value=client):
        with pytest.raises(ValueError, match="never reached stable state") as caught:
            wait_for_stack_stable_state("test-stack", timeout_seconds=90)
    assert caught.value.__cause__ is error
    delays = [c.args[0] for c in polling_clock.sleep.call_args_list]
    assert delays == [1, 2, 4, 8, 16, 30, 29]
    assert polling_clock.now == 90
    assert client.describe_stacks.call_count == len(delays)


def test_successful_status_read_resets_throttle_backoff(polling_clock):
    from deploy_with_lambda_call import wait_for_stack_stable_state

    client = MagicMock()
    client.describe_stacks.side_effect = [
        polling_error("Throttling"),
        polling_error("Throttling"),
        {"Stacks": [{"StackStatus": "UPDATE_IN_PROGRESS"}]},
        polling_error("Throttling"),
        {"Stacks": [{"StackStatus": "UPDATE_COMPLETE"}]},
    ]
    with patch("deploy_with_lambda_call.boto3.client", return_value=client):
        assert (
            wait_for_stack_stable_state("test-stack", timeout_seconds=30)
            == "UPDATE_COMPLETE"
        )
    assert [c.args[0] for c in polling_clock.sleep.call_args_list] == [1, 2, 10, 1]


@pytest.mark.parametrize("code", ["AccessDenied", "ValidationError"])
def test_stack_polling_does_not_retry_permanent_errors(polling_clock, code):
    from deploy_with_lambda_call import wait_for_stack_stable_state

    client = MagicMock()
    error = polling_error(code)
    client.describe_stacks.side_effect = error
    with patch("deploy_with_lambda_call.boto3.client", return_value=client):
        with pytest.raises(botocore.exceptions.ClientError) as caught:
            wait_for_stack_stable_state("test-stack")
    assert caught.value is error
    client.describe_stacks.assert_called_once()
    polling_clock.sleep.assert_not_called()


def test_throttled_status_reads_do_not_repeat_deployment_lambda(polling_clock):
    import io

    client, cf_client = MagicMock(), MagicMock()
    client.invoke.return_value = {
        "Payload": io.BytesIO(b'[{"stack_name":"test-stack","status":"success"}]')
    }
    cf_client.describe_stacks.side_effect = [
        polling_error("Throttling"),
        {"Stacks": [{"StackStatus": "CREATE_COMPLETE"}]},
    ]
    spec = {
        "message": {"stack_name": "test-stack"},
        "message_nr": 0,
        "total_messages": 1,
        "stack": {},
    }
    with patch("deploy_with_lambda_call.boto3.client", return_value=cf_client):
        deploy_stack(client, "deployer", spec)
    client.invoke.assert_called_once()
    assert cf_client.describe_stacks.call_count == 2


def test_terminal_stack_failure_after_throttle_is_not_retried(polling_clock):
    from deploy_with_lambda_call import wait_for_stack_stable_state

    client = MagicMock()
    client.describe_stacks.side_effect = [
        polling_error("Throttling"),
        {"Stacks": [{"StackStatus": "UPDATE_ROLLBACK_COMPLETE"}]},
    ]
    with patch("deploy_with_lambda_call.boto3.client", return_value=client):
        with pytest.raises(ValueError, match="UPDATE_ROLLBACK_COMPLETE"):
            wait_for_stack_stable_state("test-stack")
    assert client.describe_stacks.call_count == 2
    polling_clock.sleep.assert_called_once_with(1)


@pytest.mark.parametrize("timeout,interval", [(0, 10), (10, 0), (-1, 10)])
def test_stack_polling_rejects_invalid_wait_limits(timeout, interval):
    from deploy_with_lambda_call import wait_for_stack_stable_state

    with patch("deploy_with_lambda_call.boto3.client") as factory:
        with pytest.raises(ValueError, match="must be positive"):
            wait_for_stack_stable_state(
                "test-stack", timeout_seconds=timeout, poll_interval_seconds=interval
            )
    factory.assert_not_called()


def test_file_parameters(tmp_path, monkeypatch):
    from hashlib import sha256

    from deploy_with_lambda_call import resolve_file_value

    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
    manifest_dir = tmp_path / "serverless"
    manifest_dir.mkdir()
    source = tmp_path / "router.js"
    source.write_bytes(b"\r\nhello\n")

    def resolve(operator):
        return resolve_file_value({operator: "../router.js"}, manifest_dir, "Router")

    assert resolve("$file") == "\r\nhello\n"
    assert resolve("$fileHash") == sha256(source.read_bytes()).hexdigest()[:7]
    source.write_bytes(b"x" * 4097)
    with pytest.raises(ValueError, match="Router.*router.js.*4097"):
        resolve("$file")
    source.unlink()
    with pytest.raises(ValueError, match="Router.*router.js"):
        resolve("$fileHash")


def test_manifest_file_and_version_parameters(tmp_path, monkeypatch):
    import copy

    from deploy_with_lambda_call import prepare_messages

    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
    manifests = tmp_path / "serverless"
    manifests.mkdir()
    production = tmp_path / "production"
    production.mkdir()
    (production / "example.yaml").write_text("""
Parameters:
  Source: {Type: String}
  Revision: {Type: String}
  OtherRevision: {Type: String}
  Repo: {Type: String}
  Artifact: {Type: String}
Resources:
  Sample: {Type: 'AWS::CloudFormation::WaitConditionHandle'}
""")
    source = tmp_path / "first.js"
    source.write_text("first\n")
    (tmp_path / "second.js").write_text("second\n")
    rid = "b1-" + "a" * 64
    (manifests / "versions.yaml").write_text(
        yaml.safe_dump({"versions": {"org/repo": "0123456789", "org/repo#ui": rid}})
    )
    config = {
        "environment": "production",
        "repo_versions_file": "versions.yaml",
        "globals": {
            "Source": {"$file": "../first.js"},
            "OtherRevision": {"$fileHash": "../second.js"},
            "Repo": {"$version": "org/repo"},
            "Artifact": {"$version": "org/repo#ui"},
        },
        "stacks": [
            {
                "stack_name": "example",
                "template_file": "example.yaml",
                "parameters": {"Revision": {"$fileHash": "../first.js"}},
            }
        ],
    }

    def prepare():
        generations, _ = prepare_messages(
            copy.deepcopy(config), str(manifests / "stacks.yaml")
        )
        return generations[0][0]["message"]["parameters"]

    before = prepare()
    source.write_text("updated\n")
    after = prepare()
    assert before["Source"] == "first\n" and after["Source"] == "updated\n"
    assert before["Revision"] != after["Revision"]
    assert before["OtherRevision"] == after["OtherRevision"]
    assert after["Repo"] == "0123456" and after["Artifact"] == rid
