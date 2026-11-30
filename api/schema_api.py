"""Data dictionary endpoint; financial risk screening lives in the Agent's detect_financial_risk tool."""
from __future__ import annotations
import asyncio
from fastapi import APIRouter, HTTPException
from tools.finance.schema_info import get_schema_info

fin_router = APIRouter(prefix="/api/v1", tags=["schema"])

@fin_router.get("/schema")
async def get_schema():
    """Return database schema info (data dictionary)"""
    try:
        return {"schema": await asyncio.to_thread(lambda: get_schema_info().to_prompt_text())}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"schema 加载失败: {e}")
