"""The names of run events and their attributes.

A contract with the Cloud, defined in MIMICK-Cloud's common/pkg/otelattrs. The
Cloud reads a record by these names, so a name changes there first.
"""

from typing import Final

# Event names.
EVENT_TASK_PLAN: Final = "mimick.task.plan"
EVENT_TASK_START: Final = "mimick.task.start"
EVENT_TASK_STOP: Final = "mimick.task.stop"
EVENT_TASK_MESSAGE: Final = "mimick.task.message"
EVENT_TASK_OBSERVE: Final = "mimick.task.observe"
EVENT_TASK_ATTACH: Final = "mimick.task.attach"

# Every event.
RUN_ID: Final = "mimick.run.id"
SESSION_ID: Final = "mimick.session.id"
USER_ID: Final = "mimick.user.id"
EVENT_ID: Final = "mimick.event.id"
EMITTER_ID: Final = "mimick.emitter.id"
EVENT_COUNT: Final = "mimick.event.count"

# Plans.
PLAN_DIGEST: Final = "mimick.plan.digest"

# Steps. The wire calls a step a task.
TASK_ID: Final = "mimick.task.id"
TASK_NAME: Final = "mimick.task.name"
TASK_NODE: Final = "mimick.task.node"
TASK_KIND: Final = "mimick.task.kind"
TASK_PARENT: Final = "mimick.task.parent"
TASK_ATTEMPT: Final = "mimick.task.attempt"
TASK_ITERATION_PREFIX: Final = "mimick.task.iteration."
TASK_RESULT: Final = "mimick.task.result"
TASK_MARGINAL: Final = "mimick.task.marginal"
TASK_REASON: Final = "mimick.task.reason"
TASK_ERROR_SOURCE: Final = "mimick.task.error_source"

# Messages. The user's own key/value data goes under the prefix.
CODE: Final = "mimick.code"
TASK_DATA_PREFIX: Final = "mimick.task.data."

# Observations.
OBSERVATION_NAME: Final = "mimick.observation.name"
OBSERVATION_VALUE: Final = "mimick.observation.value"
OBSERVATION_TYPE: Final = "mimick.observation.type"
OBSERVATION_UNIT: Final = "mimick.observation.unit"
OBSERVATION_VERDICT: Final = "mimick.observation.verdict"
OBSERVATION_LOWER: Final = "mimick.observation.lower"
OBSERVATION_UPPER: Final = "mimick.observation.upper"
OBSERVATION_COORD_PREFIX: Final = "mimick.observation.coords."
OBSERVATION_SAMPLE: Final = "mimick.observation.sample"
OBSERVATION_SERIES_ROWS: Final = "mimick.observation.series.rows"
OBSERVATION_SERIES_FROM: Final = "mimick.observation.series.from"
OBSERVATION_SERIES_TO: Final = "mimick.observation.series.to"

# Attachments.
FILE_ID: Final = "mimick.file.id"
FILE_NAME: Final = "mimick.file.name"
FILE_SIZE: Final = "mimick.file.size"
FILE_MEDIA_TYPE: Final = "mimick.file.media_type"
