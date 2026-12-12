> **Public snapshot.** This copy is generated from a private repository and leaves out the editor's data. See [SNAPSHOT.md](SNAPSHOT.md).

# AutoScout

I built AutoScout with an acquisitions editor who scouts foreign nonfiction. Every night it checks **40 sources in 10 languages**. Each week she reviews one ranked shortlist, with links to the evidence behind each book.

**44 of her 209 foreign rights requests** were for books she first saw in AutoScout, based on a comparison of scouting reports and publisher records from July to December 5, 2026. I matched titles and dates, so the attribution is an estimate. The records don’t tell us how many requests led to deals.

[Case study](https://dmdz.dev/work/autoscout/) · [Interactive architecture](https://chillyweather.github.io/autoscout-structure-graph/) · [Ranking evaluation](https://blog.dmdz.dev/posts/autoscout-scoring/)

## Which books should she see first?

The editor used to read nearly the entire list to find the few titles she wanted. I built a scoring rubric around her preferences and kept the new scores hidden for **14 production runs**. That let me compare two orderings of the same books against her decisions without changing what she saw.

| Measure | Previous order | New order |
| --- | ---: | ---: |
| Share of the editor’s picks in the first 40% of the list | 63% | **85%** |
| Within-run AUC | 0.61 | **0.75** |

The new order puts more of her picks near the top. She can still review every candidate and makes every acquisition decision. The evaluation covers one editor’s preferences.

[Scoring code](autoscout/editorial_fit_shadow.py) · [Benchmark](autoscout/ranking_benchmark.py) · [Tests for the comparison](tests/test_issue_1104_ranking_benchmark.py)

## Try one decision rule offline

Suppose a book appears on two award lists and then on a bestseller chart. How much independent evidence does it have? AutoScout keeps all three mentions but counts each source family once.

From the repository root, run this in a shell with Python 3.12. It uses the included [candidate scoring code](autoscout/scouting_candidates.py) and synthetic data. No installation, API keys or network access are needed.

```bash
python3 - <<'PY'
from autoscout.scoring import add_signal_aggregation

book = {"source_evidence": []}
for family in ["award", "award", "bestseller"]:
    book["source_evidence"].append({"source_family": family})
    add_signal_aggregation(book)
    print(family, book["independent_signal_count"])
PY
```

Expected output

```text
award 1
award 1
bestseller 2
```

The second award adds a reference the editor can check. The bestseller chart adds a different kind of evidence.

## How the weekly review works

1. **Collect and merge.** The [nightly scan](docs/adr/0022-the-scan-runs-every-night.md) gathers mentions from configured sources and groups records for the same book across markets. Each candidate retains its source links.
2. **Flag uncertain matches.** A model can mistake a similar title for an existing Russian edition. Hiding that book could cost the editor an opportunity, so the [edition check](docs/adr/0024-russian-edition-finding-is-a-mark.md) shows the possible match and its evidence for her to verify.
3. **Rank and review.** The fit score orders undecided books. The editor can inspect the evidence, request rights or pass. A title she passed on stays hidden until something material changes, such as a new source family or stronger evidence.

## What you can run here

This public snapshot includes the offline example above, the [architecture](docs/architecture.md), [decision records](docs/adr/) and selected tests. It omits the editor’s data, live source configuration, publisher integrations and some fixtures. The full command-line workflow and test suite depend on those files and cannot run from this checkout.

In the private project, `./scripts/check` runs offline tests and compares the output of two fixture runs byte for byte. On December 12, 2026, pytest collected **16,665 tests** in the full project. I documented the design in **29 architecture decision records**.

## License

Proprietary. All rights reserved.
