# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0

try:
    from botocore.exceptions import ClientError
except ImportError:
    class ClientError(Exception):
        """dummy boto api error"""


class CustodianError(Exception):
    """Custodian Exception Base Class
    """


class InvalidOutputConfig(CustodianError):
    """Invalid configuration for an output"""


class PolicySyntaxError(CustodianError):
    """Policy Syntax Error
    """


class PolicyYamlError(PolicySyntaxError):
    """Policy Yaml Structural Error
    """


class PolicyValidationError(PolicySyntaxError):
    """Policy Validation Error
    """


class DeprecationError(PolicySyntaxError):
    """Policy using deprecated syntax
    """


class PolicyExecutionError(CustodianError):
    """Error running a Policy.
    """


class ResourceLimitExceeded(PolicyExecutionError):
    """The policy would have affected more resources than its limit.
    """
    def __init__(self, msg, limit_type, limit, selection_count, population_count):
        msg = msg.format(
            limit=limit,
            selection_count=selection_count,
            population_count=population_count)
        super(ResourceLimitExceeded, self).__init__(msg)
        self.limit = limit
        self.limit_type = limit
        self.selection_count = selection_count
        self.population_count = population_count


class ResourceGroupTagError(PolicyExecutionError):
    """The resource groups tagging api failed to modify some resources.

    The tagging api reports per resource failures within a successful
    response, so this is deliberately not a botocore ClientError: there is
    no single error code for the call. ``errors`` maps each failed resource
    arn to its FailedResourcesMap entry (ErrorCode, ErrorMessage, StatusCode).
    """

    def __init__(self, operation_name, errors):
        self.operation_name = operation_name
        self.errors = errors
        super().__init__(self.format_message(operation_name, errors))

    @staticmethod
    def format_message(operation_name, errors):
        by_code = {}
        for arn, error in sorted(errors.items()):
            by_code.setdefault(error.get('ErrorCode', 'Unknown'), []).append(arn)
        summary = ", ".join(
            "%s: %d" % (code, len(arns)) for code, arns in sorted(by_code.items()))
        detail = "; ".join(
            "%s: %s" % (code, ", ".join(arns)) for code, arns in sorted(by_code.items()))
        return "%s failed for %d resources (%s) %s" % (
            operation_name, len(errors), summary, detail)

    @classmethod
    def merge(cls, errors):
        """Combine the errors from several batches of one operation."""
        merged = {}
        for e in errors:
            merged.update(e.errors)
        return cls(errors[0].operation_name, merged)
