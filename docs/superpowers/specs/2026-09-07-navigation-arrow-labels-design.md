# Navigation arrow labels design

## Goal

Make the reader's paging controls communicate direction visually while retaining
their existing accessible text and behavior.

## Design

Update the two existing buttons in `reader/static/index.html` to use the labels
`← Previous` and `Next →`. No new dependency, icon asset, layout change, or
JavaScript behavior is needed; the Unicode arrows are part of the button text
and therefore remain available to assistive technology.

## Verification

Extend the browser app test fixture/assertions to check both labels, then run
the relevant Node browser tests plus the repository's Python tests and lint.

## Activation

Static files are read from disk on every request, so frontend-only changes do
not require `deploy/deploy.sh` or a service restart. If a restart is desired,
use `sudo systemctl restart tsumego.service`.
