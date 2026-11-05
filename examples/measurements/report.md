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
```

# Measurement example

This example uses invented measurements to demonstrate the reporting framework.
The report supplies the data connection and parameter. The library supplies the query,
the charts, and the table formatting.

## Trend

{{ chart:trend }}

## Spread

{{ chart:spread }}

## Measurements

{{ table:trend }}
