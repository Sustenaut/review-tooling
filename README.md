# review-tooling

Code for working with a corpus of signed facts and paper extracts, and the
review service for suggested concepts. **Code only: no data.** Gathered data
stays private until an explicit publishing step puts it somewhere public, so
this repository holds no registry, extract or object. Its tests run on made-up
data in `tests/fixtures/root/`.

| Part | What it does |
|---|---|
| `review_tooling/facts` | Composes and signs a facts registry (`corpus/registry.json`) and checks prose against it |
| `review_tooling/sources` | Adds, lints, checks, gathers and uploads paper extracts (`corpus/sources/`) |
| `review_tooling/suggest` | Has a model draft concepts for the extracts, signed as triage for review |
| `review-site/` | The review service (review.sustenaut.eu), where people review those suggestions |

## Using it

The tools read and write `corpus/` in the repository they run from (or
`$SOURCES_ROOT`), and that repository holds the data. Sustenaut/business-plan
installs them at a tag:

```sh
pip install "review-tooling @ git+https://github.com/Sustenaut/review-tooling@vX.Y.Z"
python -m review_tooling.facts lint
python -m review_tooling.sources check
```

The signed objects aren't in git: `facts fetch` and `facts upload`, and `sources fetch` and
`sources upload`, move them to and from private tenants on storage.sustenaut.eu with
`$SOURCES_TOKEN`, the job's OpenID Connect token, or the person's own from
`integrations storage-token` (install it with `uv tool install pubint`). The first time, and
once a day after, that opens the team sign-in in a browser; storage lets the person in by
the role a controller gave them.

The suggestion job also needs `review-tooling[suggest]`. Gathering and
signing need a `pub` from publet-cli.

## Releasing

[pubrel](https://github.com/Sustenaut/pubrel) versions this package. A pull request
that changes code records it with `pubrel add`. To release, run `pubrel prepare` on a
clean main, in a checkout that has this corpus's key (`corpus/.publet/signing.key`,
git-ignored, on the machine that signs), and merge the pull request it opens. CI then
tags `vX.Y.Z`, makes the GitHub release, and attaches the wheel. A consumer moves to it
by changing its pin.

## Testing

```sh
uv venv --python 3.14 .venv && uv pip install --python .venv/bin/python -r requirements.lock
.venv/bin/python -m pytest -q tests
```

Tests that need `pub` skip without one. The repository holding the real registry
tests its own data as well.
