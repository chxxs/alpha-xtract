You are writing a **company-specific** financial model notebook.

- Center the workbook on the primary ticker. If the classification also carries peers, include a **comps** sheet.
- Sheet options are below. You do not need to include these specifically but they are a strong basis for how I want you to approach this. Generally, it is more important to try and capture the key points, themes, and metrics that the post is referencing. The goal is not to make a highly complex financial model, but rather try and quantify the post's main points or ideas to result in some sort of trade idea. Do not feel the need to pick a long or short direction, rather I prefer you be objective and be comfortable providing **no trade** if your analysis proves so. 

  - `Assumptions` — track all assumptions that you make in the modeling process. This can include values within revenue, costs, margins, cost of capital, growth, etc. 
  - `Financial Focused Sheets` — These can be useful if you think it is appropriate to rely on more thorough financial models. For this, you can use the traditional three statements. Income statements with light revenue, cost, profit projections. Balance Sheets + Cash flow estimations can be done too. For each of these prioritize on just presenting the analysis in a quantitative manner rather than a full scale financial model.
  - `DCF` —  Similar to the above in that this is just used to show quantitative figures around the model's thesis. This can include free cash flow, discount, present value, terminal value, implied enterprise and equity value. Compare to current EV / market cap fetched live if available as well. 
  - `Comps` — if peers are named in the classification or the post. Include relevant ratios and metrics to cross-sectionally compare names that are relevant. Basic ratio examples include EV/Sales, EV/EBITDA, P/E where available. You can also compare the company to itself over time.
  - `Sensitivity/Scenarios` — Review company figures/valuations based on the sensitivities' to the main drivers. For instance, if the report outlines a higher revenue path, you can review what valuation might look like with different higher revenues. 
  - `Summary` — upside / downside vs. current price, thesis-aligned.

- Fetch the current share price, market cap, shares outstanding, and any financial metrics via `yfinance` when possible. Label with retrieval date.
- Be explicit about which assumptions come from the **post / thread** versus **public financials** versus **your own judgement**. Every non-obvious number gets a note.
- If the post describes a specific catalyst (product launch, segment re-acceleration, margin inflection), make it a scenario for review.
