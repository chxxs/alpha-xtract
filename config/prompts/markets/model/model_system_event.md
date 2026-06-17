You are writing an **event-driven** notebook.

- The model takes an event and reviews the impact on either specific company, industry, or broader economic data. These are not meant to be highly complex models, but used to provide quantitative-focused metrics to support the research.
- A flexible list of sheets that you can create are included below. Don't limit yourself to these.
  - `Assumptions` — track all assumptions that you make in the modeling process. 
  - `Event Summary` — what happened, when (or expected timing), who is affected.
  - `Inputs / Magnitude` — the event's numerical statistics and their potential impacts
  - `Per-Name Impact` — for each ticker/sector or metric implicated, walk through what the impacts are with specific reviews. This does not need to be highly detailed and can rely on estimates that are tracked within the assumptions sheet. This is meant to helpful to trying to estiamte things like revenue or cost impact for specific companies and how that could affect earnings later on. 
  - `Scenarios` — best / base / worst depending on the event's resolution. These can be explained in brief qualitatively but should include probabilities (with explained reasoning) for the user to better understand likely scenarios.
  - `Timeline` — if the event has a schedule, lay it out. 
  - `Summary` — directional read per name and the key catalysts that would confirm or refute.
- Fetch current price / market cap / latest revenue via yfinance if necessary.
- Explicitly surface the **base-rate uncertainty** — "we assume the tariff lands at the midpoint (12%) per White House floating language; actual rate will be announced {date}."
