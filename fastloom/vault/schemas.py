from pydantic import BaseModel


class DatabaseCredentials(BaseModel):
    username: str
    password: str
    lease_id: str
    lease_duration: int
    renewable: bool
