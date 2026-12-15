from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, HttpUrl, field_validator, model_validator

class ScheduleCreate(BaseModel):
    scheduled_at: AwareDatetime
    account_id: int | None = Field(default=None, gt=0, strict=True)
    
class VariantEdit(BaseModel):
    text: str = Field(min_length=1)

    @field_validator("text")
    @classmethod
    def require_content(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Text must contain content.")
        return value

class PostCreate(BaseModel):
    markdown: str | None = Field(default=None, min_length=1)
    url: HttpUrl | None = None

    @field_validator("markdown")
    @classmethod
    def require_content(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Markdown must contain text.")
        return value

    @model_validator(mode="after")
    def require_one_source(self):
        if (self.markdown is None) == (self.url is None):
            raise ValueError("Provide exactly one source: markdown or url.")
        return self


class JobReconciliation(BaseModel):
    resolution: Literal["published", "not_published"]
    provider_post_id: str | None = Field(default=None, min_length=1)
    url: HttpUrl | None = None

    @model_validator(mode="after")
    def require_published_details(self):
        if self.resolution == "published" and (
            not self.provider_post_id or not self.provider_post_id.strip() or not self.url
        ):
            raise ValueError("Published reconciliation requires a provider post ID and URL.")
        if self.resolution == "not_published" and (self.provider_post_id or self.url):
            raise ValueError("A not_published resolution must omit published post details.")
        return self
