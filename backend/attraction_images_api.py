from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, StringConstraints

from .attraction_images import MAX_IDS, AttractionImage, AttractionImageResolver
from .supabase import SupabaseSession


class ImageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    poi_ids: list[Annotated[str, StringConstraints(min_length=1, max_length=256)]] = []


class ImageResponse(BaseModel):
    images: dict[str, AttractionImage]


def create_images_router(resolver: AttractionImageResolver, authenticated) -> APIRouter:
    router = APIRouter(tags=["attraction images"])

    @router.post("/trips/{trip_id}/attraction-images")
    async def attraction_images(trip_id: UUID, request: ImageRequest,
                                session: SupabaseSession = Depends(authenticated)) -> ImageResponse:
        """Thumbnail metadata for the visible attractions. Never blocks or fails recommendations or planning."""
        await session.trip(trip_id)  # ownership check
        return ImageResponse(images=await resolver.resolve(request.poi_ids[:MAX_IDS]))

    return router
