"""Column meanings: the model's output contract (Appendix D.1) and the stored item."""

from __future__ import annotations

from typing import ClassVar, Literal

from pydantic import BaseModel, Field, field_validator

from gaia.domain.enums import PII, SemanticType
from gaia.domain.review import ReviewFields


class Alternative(BaseModel):
    business_name: str
    confidence: float = Field(ge=0.0, le=1.0)


class CodeGuess(BaseModel):
    """What a code may stand for, from its letters alone. Shown as a guess to correct, never published (D-268)."""

    value: str
    meaning: str


class ColumnMeaningProposal(BaseModel):
    column_name: str
    business_name: str
    description: str
    semantic_type: SemanticType
    unit: str | None = None
    pii: PII = PII.NONE
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[str] = Field(min_length=2, max_length=5)
    alternatives: list[Alternative] = Field(default_factory=list)
    question_for_owner: str | None = None
    code_guesses: list[CodeGuess] = Field(default_factory=list)

    @field_validator("question_for_owner")
    @classmethod
    def _blank_is_none(cls, v: str | None) -> str | None:
        return v if v and v.strip() else None


class ColumnMeaningsResponse(BaseModel):
    """Output of prompt ``column_meanings.v1``."""

    KEEP_VALID: ClassVar[str] = "columns"  # a column left out is marked as skipped by the model
    table_summary: str
    table_business_name: str = ""
    columns: list[ColumnMeaningProposal]


class ColumnOpinion(BaseModel):
    column_name: str
    verdict: Literal["agree", "disagree", "unsure"]
    reason: str = ""

    @field_validator("verdict", mode="before")
    @classmethod
    def _lower(cls, v: object) -> object:
        return v.strip().lower() if isinstance(v, str) else v

    @field_validator("reason")
    @classmethod
    def _short(cls, v: str) -> str:
        return " ".join(str(v or "").split())[:300]


class SecondOpinionResponse(BaseModel):
    """Output of prompt ``second_opinion`` (D-187): another model's check of drafted column meanings."""

    KEEP_VALID: ClassVar[str] = "columns"
    columns: list[ColumnOpinion]


class TableDescriptionResponse(BaseModel):
    """Output of prompt ``table_description.v1`` (D-140)."""

    description: str = Field(min_length=1, max_length=1000)
    grain: str = ""
    key_columns: list[str] = Field(default_factory=list)
    source_system: str = ""
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[str] = Field(default_factory=list, max_length=5)


class ColumnMeaning(ReviewFields):
    """A stored row of ``gaia_column_meanings``."""

    meaning_id: str
    asset_id: str
    column_name: str
    data_type: str | None = None
    business_name: str = ""
    description: str = ""
    semantic_type: SemanticType | None = None
    unit: str | None = None
    pii: PII | None = None
    alternatives: list[Alternative] = Field(default_factory=list)
    question_for_owner: str | None = None
