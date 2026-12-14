"""Entry point of the hub-tasks Lambda function."""

from hub_tasks.run import handle


def lambda_handler(event, context):
    return handle(event or {}, context)
