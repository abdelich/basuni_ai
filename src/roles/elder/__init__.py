from ..base import RoleDescriptor, register
from .bot import create_elder_bot

register(RoleDescriptor(role_key="elder", create_bot=create_elder_bot))
