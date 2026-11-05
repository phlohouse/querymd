```report
title: Measurement example
include:
  - library/trend.yml
parameters:
  series: alpha
sources:
  measurements:
    type: csv
    path: data.csv
```

# Measurement example

This example uses invented measurements to demonstrate the reporting framework.
The report supplies the data connection and parameter. The library supplies the query and chart.

## Trend

{{ chart:trend }}

## Measurements

{{ table:trend }}
