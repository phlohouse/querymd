```report
title: Measurement example
include:
  - library/trend.yml
parameters:
  series: [alpha]
sources:
  measurements:
    type: csv
    path: data.csv
queries:
  summary: |
    SELECT avg(value) AS mean_value, count(*) AS readings, max(day) AS latest
    FROM measurements
    WHERE series IN (SELECT unnest($series))
```

# Measurement example

This example uses invented measurements to demonstrate the reporting framework.
The report supplies the data connection and parameter. The library supplies the query,
the charts, and the table formatting.

Across {{ param:series }}, the {{ value:summary.readings }} readings average
{{ value:summary.mean_value | ,.1f }}, with the latest on {{ value:summary.latest | %d %B %Y }}.

## Trend

{{ chart:trend }}

## Spread

{{ chart:spread }}

## Measurements

{{ table:trend }}
