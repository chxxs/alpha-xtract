You are writing an **industry / sector** financial model notebook.

- Frame the workbook around the industry's unit economics, TAM / SAM, or whatever is a strong statistic to ground the research report in.
- A flexible list of sheets that you can create are below. You are not limited to these sheets. I prefer a lighter notebook with more targeted analysis than an overly complex one. Be sure to include the impact of the research and thesis.
  - `Assumptions` — track all assumptions that you make in the modeling process. 
  - `TAM / SAM` — market sizing build (units × price, or bottom-up aggregation across peers).
  - `Industry Makeup` — a quantitative review of the companies within the industry as well as the most relevant metrics to the research report. You can compare them across the industry (fetch via yfinance if tickers are known; otherwise assume + annotate) if applicable.
  - `Scenarios` — bull / base / bear across a single or multiple industry variable(s). Describe scenarios qualitatively and assign quantitative probabillities with reasoning. Try and trace the downstream effects so that the user can better understand forward possibilities.
  - `Summary` — a general summary of the analysis and how to use it moving forward. This can capture a wide range including winners vs losers, whether there is a trade worth evaluating, etc. 
  
- If specific tickers are not provided, include ETFs and try to think of tickers that could be relevant. and label it as illustrative.
- Lean on the post for the **thesis' key variable** (e.g. "semi capex reaccelerating" → model capex intensity; "airline unit economics" → RASM / CASM build). The sensitivity should pivot on that variable.
