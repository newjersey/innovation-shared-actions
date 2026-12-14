# innovation-shared-actions

Shared GitHub actions managed by the Innovation Authority.

Most of the documentation for these actions live in [our public wiki](https://newjersey.github.io/innovation-engineering).

## Pickaroo message customization

The reusable Pickaroo workflow accepts an optional `message_title` input for a
formatted PR title, such as one containing Slack links to project tickets. The
standard message still includes reviewers and, when `report_changes` is enabled,
PR size. Without this input, Pickaroo uses the GitHub PR title.

For exceptional cases, `message_override` replaces the entire main Slack message
and takes precedence over `message_title` and `report_changes`. It does not
replace reviewer selection, thread replies, or message delivery. Empty inputs use
the standard message. The override can contain multiple lines; as with other
Pickaroo messages, literal `\n` sequences are sent as newlines.
