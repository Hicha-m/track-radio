"""What the browser reads in each response (fields found in app/static/*.js).

Strict types: a renamed field or a changed type breaks the page silently in the
browser; here it fails a test. Extra fields are allowed: adding is not breaking."""

from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr


class Contract(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)


class Metadata(Contract):
    track_id: StrictStr = Field(min_length=1)
    status: StrictStr
    cover_url: StrictStr | None = None


class RankedTrack(Contract):
    artist: StrictStr | None
    title: StrictStr = Field(min_length=1)
    plays: StrictInt = Field(ge=1)
    metadata: Metadata


class PreparedView(Contract):
    """charts.js: calculated_at, since, until, stale, pending, stale_after, items."""

    model_config = ConfigDict(extra="allow", strict=False)
    calculated_at: AwareDatetime
    since: AwareDatetime | None
    until: AwareDatetime
    stale: StrictBool
    pending: StrictBool
    stale_after: StrictInt = Field(ge=60)
    items: list[RankedTrack]


class InitialChart(Contract):
    """The ranking embedded in the home page (#chart-initial), read by charts.js."""

    days: Literal["1", "7", "30", "all"]
    stations: list[StrictStr]
    snapshot: PreparedView


class PlayingMetadata(Contract):
    track_id: StrictStr = Field(min_length=1)
    cover_url: StrictStr | None = None


class PlayingTrack(Contract):
    artist: StrictStr | None
    title: StrictStr
    metadata: PlayingMetadata


class StationNow(Contract):
    """stations.js and player.js: station_id, status, observed_at, fresh_until, track."""

    model_config = ConfigDict(extra="allow", strict=False)
    station_id: StrictInt
    status: Literal["current", "last_known", "hidden", "unavailable"]
    observed_at: AwareDatetime | None
    fresh_until: AwareDatetime | None
    track: PlayingTrack | None


class NowPlaying(Contract):
    model_config = ConfigDict(extra="allow", strict=False)
    checked_at: AwareDatetime
    fresh_for_seconds: StrictInt
    items: list[StationNow]


class Revision(Contract):
    revision: StrictStr = Field(pattern="^[0-9a-f]{64}$")


class Version(Contract):
    revision: StrictStr = Field(min_length=1)
    assets: StrictStr = Field(pattern="^[0-9a-f]{12}$")


class ExplorePage(Contract):
    """dashboard.js and stations.js: items, page, page_size, has_more."""

    items: list[dict]
    page: StrictInt = Field(ge=1)
    page_size: StrictInt = Field(ge=1)
    has_more: StrictBool


class Detail(Contract):
    detail: StrictStr | list
