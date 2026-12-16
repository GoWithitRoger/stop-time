# Product notes

Every number below comes from my own family's trips, in small samples, with the sample stated.

## Who it is for and the moment it serves

A parent deciding when to walk out to the bus stop. Only my family uses it, on one route.

## What the existing app gives and what it does not

My district's parent app has a published schedule and, on a good day, a live dot on a map. Neither says when the bus will reach my stop. The bus waits at other stops, leaves school late, and runs earlier or later on different days.

The feed has limits I cannot fix. On one morning in September the source answered 136 requests and none held a fresh position; the newest fix was about 27 minutes old. The collector does not build a live estimate from a stale fix.

## The one number and why a range

The page shows one time, a range and a progress line, because a single time promises more than the data supports. While the bus is moving, the range is the central 20th to 80th percentile of adjusted remaining times from comparable past trips, plus a 30 to 60 second buffer. That is a typical-range heuristic, not a probability, and I publish no confidence percentage until a separate validation protocol exists. An estimate built only on past trips is labeled "Preliminary estimate". When the bus is waiting at the stop before mine, the page says "earliest arrival", because the estimate then assumes the bus leaves right now.

## What good means and how every estimate is scored

- **Error at fixed lead times:** for each trip, the one estimate nearest 20, 15, 10, 5 and 1 minutes before arrival. Each day counts once.
- **Bias:** signed error, so a consistently late estimate shows as positive.
- **Range coverage and width.**

The journal records every estimate when it is issued. An estimate counts only if issued before arrival, and past estimates are never rebuilt to look live. The outcome is the bus entering a small area around my stop, not reaching the curb.

## Decisions and trade-offs

- **Automatic "arrival soon" notices stay off** until checked against issued estimates. Only alerts based on an observed bus position ship, and each device opts in.
- **I removed a free-flow road-time fallback.** In live estimates it double-counted congestion already in the bus's own history, which made afternoon estimates run late. A second copy in the morning planning forecast had never been used, so it went too.
- **No machine learning.** The estimate is medians and weighted quantiles of past trips.
- **I rejected a manual curb-form pilot** (a form for hand-logging physical curb-arrival times instead of scoring against automatic GPS stop-area entry) on 18 October 2026.
- **The family page publishes only times and coarse states**, behind a shared code.

## What the evidence showed

- An 18 October analysis of 12 afternoon dates, scored 10 to 15 minutes before arrival, found estimates about 2.5 to 3.5 minutes late on average. It was exploratory, with no significance test.
- In the 5 November re-score (6 days of the fixed version against 10 earlier afternoon days), afternoon live error 15 minutes out fell from 3.8 to 1.8 minutes and bias from +3.4 to +0.9. It is observational, with weather and driver uncontrolled.
- **What did not improve:** morning live estimates. Error at 20, 15 and 10 minutes out was 5.4, 4.0 and 2.1 minutes against 5.9, 3.1 and 1.9 before. Daily errors swing between about -7 and +7 minutes: trip-to-trip variance, not a bias one correction removes.
- Morning live ranges contained the real arrival on 2 of 6 days at 20 minutes, 3 of 6 at 15 and 2 of 6 at 10.
- Planning forecasts made well before departure were about 2 minutes off and always covered (24 lead-matched cells), but their ranges are about 18 minutes wide.
- On 3 days an estimate rested on a single past trip. The two issued 10 to 20 minutes out missed by 5.6 minutes on average. Too few to conclude from.

## What I would do next, and what would change my mind

I did not retune the ranges on six days of data. I wrote a rule instead. Once the fixed version has 10 service days per direction, if pooled morning live coverage at 10 to 20 minutes is still under 50%, widen those bands to the version's own 20th to 80th percentile errors plus the existing buffer. At 50% or more I leave them. Afternoon and other lead times stay as they are. I have no result for this check yet.

If mid-trip misses recur, I would decline a history match of fewer than 3 trips. Morning arrivals about 5 minutes earlier since 13 October are unexplained.

## What I would not do

- **Run it as a service for anyone else.** It has run for one family, mine. I share the code so another parent can run their own copy on their own account; I do not host it for others.
- **Write anything to the service.** It only reads.
- **Poll faster than every 30 seconds.** On the stale-feed morning, repeated requests returned the same delayed fix.
