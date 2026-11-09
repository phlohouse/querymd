```report
title: Weekly batch review
eyebrow: "Weekly report · {{ value:period.label }}"
tags:
  - {text: On target, status: good}
  - "{{ value:summary.batches }} batches"
  - "{{ value:summary.lines }} lines"
include:
  - library/batches.yml
parameters:
  week: 2026-11-02
  target: 0.75
sources:
  batches:
    type: csv
    path: data/batches.csv
```

# Weekly batch review: yields held, one line needs attention.

Mean yield was {{ value:summary.mean_yield | .1% }} across {{ value:summary.batches }} batches,
with {{ value:summary.on_target }} at or above the {{ param:target | .0% }} target. Line B is back
to normal after the media change, while Line E has run below 70% for two weeks and should be
reviewed before next week's starts.

{{ stats:headline }}

## What changed

:::: cards
::: card
#### Line B recovered after the media change

Mean yield rose from {{ value:recovered.before | .1% }} over the three weeks before the change
to {{ value:recovered.now | .1% }} this week, with fewer deviations.

[Deviations {{ value:recovered.deviations_before }} → {{ value:recovered.deviations_now }}]{.chip}
:::

::: card
#### Line E is running low

{{ value:at_risk_summary.batches }} batches over two weeks averaged
{{ value:at_risk_summary.mean_yield | .1% }}, with {{ value:at_risk_summary.deviations }}
deviations raised.

[Below 70% for 2 weeks]{.chip .warn}
:::
::::

{{ chart:weekly_yield }}

Mean yield has stayed between {{ value:yield_range.low | .1% }} and {{ value:yield_range.high | .1% }}
for {{ value:yield_range.weeks }} weeks. Without Line E, this week's mean would be
{{ value:without_at_risk.this_week | .1% }}, up from {{ value:without_at_risk.last_week | .1% }}
last week.

## By line

{{ table:lines }}

::: callout warn At risk
**Line E has been below 70% for two weeks**

Yields fell after the 26 Oct campaign started, and deviations are up. Check the feed lot and
seeding density before next week's starts.

{{ table:at_risk }}
:::
