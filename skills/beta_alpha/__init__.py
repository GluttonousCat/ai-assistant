"""
beta_alpha — industry-chain Beta / single-stock Alpha module

Entry points other layers use:
- beta_alpha.skills.beta.BetaSkill / beta_alpha.skills.alpha.AlphaSkill (Agent skills)
- beta_alpha.analysis.chain_analysis (quant) / chain_extract (report segment extraction)
- beta_alpha.forge.forge_chain / save_chain_yaml (seed-chain drafting and saving, used by api/chains_api.py)

The DDL of fin.chain_extract lives in storage/schema/industry.py. Verification:
pytest tests/skills/beta_alpha; after editing a chain template run
python -m skills.beta_alpha.analysis.chain_analysis <chain_id>
"""
