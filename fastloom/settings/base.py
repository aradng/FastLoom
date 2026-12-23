from re import Pattern

from pydantic import (
    BaseModel,
    Field,
    computed_field,
)

from fastloom.meta import infer_project_name


class ProjectSettings(BaseModel):
    PROJECT_NAME: str = Field(default_factory=infer_project_name)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def API_PREFIX(self) -> str:
        return f"/api/{self.PROJECT_NAME}"


class FormLimitsConfig(BaseModel):
    max_fields: int | None = Field(default=None, ge=0)
    max_files: int | None = Field(default=None, ge=0)
    max_part_size: int | None = Field(default=None, ge=0)


class FastAPISettings(ProjectSettings):
    DEBUG: bool = True
    DOCS_ENABLED: bool = True
    EXCLUDED_ENDPOINTS: tuple[Pattern | str, ...] = (
        r"/api/\w+/healthcheck",
        r"/healthcheck",
    )
    MAX_BODY_SIZE: int | None = Field(default=None, ge=0)
    FORM_LIMITS: FormLimitsConfig | None = None


class MonitoringSettings(ProjectSettings):
    ENVIRONMENT: str
