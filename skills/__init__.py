"""
领域技能层 (skills): 每个 Skill 是一个领域方法单元, 由调用方直接实例化
(ReportSkill()、FinQuerySkill() 等), 不经过注册表或关键词路由。

- fin_query:      财务数据问答 (Text-to-SQL)
- report:         研报解读
- scanned_report: 扫描件 OCR
- beta_alpha:     产业链 Beta / 个股 Alpha (skills/beta_alpha/skills)
"""
from skills.base import BaseSkill, SkillContext

__all__ = [
    "BaseSkill",
    "SkillContext",
]
