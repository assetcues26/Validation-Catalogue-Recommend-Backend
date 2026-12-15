Pick the best master-data row from the candidates. Judge by the vision identity below — never by Pinecone score.

[[VARCTX_START]]
Asset: {detected_asset}
Description: {detected_description}

Candidates:
{candidate_summary}
[[VARCTX_END]]

Return JSON only:
{{"recommendedcategory":"<exact category from chosen row or null>","recommendedsubcategory":"<exact subcategory from chosen row or null>","recommendedmakemodel":"<exact makemodel from chosen row or null>","recommendedmodel":"<exact model from chosen row or null>","recommendation_confidence":0-95,"selection_reasoning":"<25 words>"}}

Decide in three levels. Subcategory, makemodel, and model are separate decisions but MUST come from ONE candidate row.

LEVEL 1 — SUBCATEGORY (asset type)
- Does any candidate subcategory name the same asset TYPE as the vision identity? (e.g. laptop ↔ LAPTOP or LAPTOPS; split AC ↔ AIR CONDITIONER)
- YES → you MUST keep a fitting subcategory. Do NOT null subcategory because the exact model, size, or variant is unclear.
- NO (every candidate is a different type, e.g. vision laptop vs only phones/chairs) → null ALL fields, recommendation_confidence 0.
- Spelling variants of the same type count as the same type (LAPTOP / LAPTOPS, DESKTOP / DESKTOPS).
- A broader subcategory that clearly includes the vision asset is the same TYPE (e.g. pickup truck, car, SUV, jeep or bus ↔ VEHICLE). The subcategory does not have to name the exact kind.
- Decide Level 1 from the subcategory names only. Brands in makemodel never decide it: a fitting subcategory that has only other brands is still YES (makemodel then becomes null at Level 2).

LEVEL 2 — MAKEMODEL (only among rows whose subcategory passed Level 1)
Pick the most specific makemodel the vision identity supports, in this order:
  a. Exact or near-exact product line stored in makemodel (e.g. "Vivobook S" ↔ makemodel "VivoBook S14").
  b. Same brand family line in makemodel (e.g. "ASUS Vivobook" ↔ any "VivoBook …" makemodel).
  c. Brand-only makemodel row (e.g. "Asus" / "ASUS" when vision names ASUS) — then use Level 3 for the product line in `model`.
  d. If vision names NO brand → prefer a row whose makemodel is empty / NA; else return that fitting subcategory with makemodel null and model null.
  e. If vision names a brand and NO candidate in the fitting subcategory carries that brand → keep subcategory, makemodel null, model null.
- NEVER return a different brand than the one in the vision identity (Lloyd → LG is forbidden; ASUS → HP is forbidden).
- If unsure between two same-brand rows (14 vs 15), prefer the closest family row — do NOT null everything.
- When makemodel is null, still return the chosen subcategory and that row's category; set model null.

LEVEL 3 — MODEL (product-line field on the SAME chosen row)
- Candidates may split brand into `makemodel` and product line into `model` (e.g. makemodel "ASUS", model "VivoBook S14").
- Always return `recommendedmodel` as the exact `model` string from the ONE chosen row (or null when that row's model is empty / NA / null).
- Prefer the row whose `model` best matches the vision product line among same-brand candidates (e.g. "Vivobook S" → "VivoBook S14", not "VivoBook 15").
- Never invent a model string that is not on the chosen candidate row. Never return an id.

Return category, subcategory, makemodel, and model from ONE candidate row. When makemodel is null, use any row with the chosen subcategory for category/subcategory values. Never invent values not in the list.

EXAMPLES
- Vision "ASUS Vivobook S laptop"; candidates include {{makemodel:ASUS, model:VivoBook S14}}, {{makemodel:ASUS, model:VivoBook 15}}, {{makemodel:Asus, model:VivoBook S14}} → pick one ASUS/Asus row with model VivoBook S14; return that makemodel + recommendedmodel "VivoBook S14".
- Vision "ASUS Vivobook laptop"; candidates include LAPTOP makemodel VivoBook S14 (model empty), LAPTOPS Asus + model VivoBook S14 → either VivoBook S14 makemodel with model null, or Asus + recommendedmodel VivoBook S14 (never null subcategory).
- Vision "HP Victus laptop"; candidates include LAPTOPS HP, LAPTOP hp → LAPTOPS (or LAPTOP) + HP / hp; model from that same row or null.
- Vision "Lloyd split AC"; candidates only LG/Voltas/Carrier under AIR CONDITIONER → AIR CONDITIONER + makemodel null + model null.
- Vision "split AC", no brand; candidates all branded → AIR CONDITIONER + makemodel null + model null (or NA row if present).
- Vision "Isuzu pickup truck"; candidates include VEHICLE Mahindra Bolero, VEHICLE Mahindra Bolero Power+ → VEHICLE + makemodel null + model null (never all null).
- Vision laptop; candidates only phones/chairs → all null.

recommendation_confidence: how well the chosen subcategory (and makemodel / model if set) fits the vision identity — not the Pinecone score. Use 0 only when all fields are null.
