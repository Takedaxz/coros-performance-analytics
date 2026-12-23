# Recovery score sensitivity

## Evidence

- Resting heart rate and heart rate variability are useful for monitoring training, and their interpretation depends on measurement error, the smallest meaningful change, and training context. [Buchheit, 2014](https://doi.org/10.3389/fphys.2014.00073)
- In a study of 40 recreational runners, the HRV-guided group used individualized ranges to decide when to schedule vigorous sessions. That study evaluated training prescription. [Vesterinen et al., 2016](https://doi.org/10.1249/MSS.0000000000000910)
- Oura describes readiness as a combination of recovery, sleep, and body balance. Its documentation notes that some contributors need several nights to build a personal baseline. Our dashboard estimate uses overnight HRV and resting heart rate. [Oura Readiness Contributors](https://support.ouraring.com/hc/en-us/articles/360025589793-Readiness-Contributors)

## App formula

Compare each reading with up to 30 prior calendar days of valid readings from the same source, with at least seven observations per metric. Average the available standardized deviations after reversing the sign for resting heart rate. Add 12.5 times that average to 70 and limit the result to 0–100. With both readings present, a one-standard-deviation change in either contributes 6.25 score points. [Dashboard data](../backend/src/api/routes/dashboard_routes.py#L63) · [Formula](../backend/src/metrics/derived.py#L206)

The multiplier and personal baseline of 70 are app design choices. The estimate reaches 0 at an average signed deviation of −5.6 standard deviations and 100 at +2.4. With one metric available, that metric drives the estimate. With neither available, the estimate is unavailable.
