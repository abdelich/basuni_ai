from ..base import RoleDescriptor, register
from .bot import create_judge_bot

# judge — первый ИИ-судья; judge_2, judge_3 — дополнительные (свои токены DISCORD_TOKEN_JUDGE_2 и т.д.)
for _key in ("judge", "judge_2", "judge_3"):
    register(RoleDescriptor(role_key=_key, create_bot=lambda deps, rk=_key: create_judge_bot(deps, rk)))
