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
    """The Resource Groups Tagging API failed to change some resources.

    The tagging API reports each failed resource inside a successful
    response, so the call has no single error code. For that reason this
    class is not a botocore ClientError. ``errors`` maps each failed
    resource ARN to its FailedResourcesMap entry (ErrorCode, ErrorMessage,
    StatusCode).
    """

    def __init__(self, operation_name, errors):
        self.operation_name = operation_name
        self.errors = errors
        super().__init__(self.format_message(operation_name, errors))

    @staticmethod
    def format_message(operation_name, errors):
        codes = {}
        groups = {}
        for arn, error in sorted(errors.items()):
            code = error.get('ErrorCode', 'Unknown')
            codes[code] = codes.get(code, 0) + 1
            groups.setdefault((code, error.get('ErrorMessage', '')), []).append(arn)
        summary = ", ".join("%s: %d" % item for item in sorted(codes.items()))
        # Some codes mean little without the message, so show the message
        # once for each group.
        detail = "; ".join(
            "%s%s: %s" % (code, message and " (%s)" % message, ", ".join(arns))
            for (code, message), arns in sorted(groups.items()))
        return "%s failed for %d resources (%s) %s" % (
            operation_name, len(errors), summary, detail)

    @classmethod
    def merge(cls, errors):
        """Combine the errors from several batches of one operation."""
        merged = {}
        for e in errors:
            merged.update(e.errors)
        return cls(errors[0].operation_name, merged)
