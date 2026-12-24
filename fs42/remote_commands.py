"""Transport-neutral tuning intents shared by physical and viewer remotes.

The physical adapter serializes the legacy queue/socket payload; the viewer
adapter validates its existing wire arguments. Neither selects an actor or
performs authorization, dispatch, or playback mutation.
"""
from dataclasses import dataclass
from enum import Enum


class ChannelAction(str, Enum):
    TUNE = "tune"
    UP = "channel_up"
    DOWN = "channel_down"
    PREVIOUS = "previous"


@dataclass(frozen=True)
class ChannelCommand:
    action: ChannelAction
    channel_number: int | None = None

    @classmethod
    def from_physical_channel(cls, channel: str):
        # Retain the legacy URL grammar (including its numeric range).
        if channel.isnumeric():
            return cls(ChannelAction.TUNE, int(channel))
        if channel == "up":
            return cls(ChannelAction.UP)
        if channel == "down":
            return cls(ChannelAction.DOWN)
        return None

    @classmethod
    def from_viewer(cls, action, args):
        if not isinstance(action, str) or not isinstance(args, dict):
            raise ValueError("Invalid tuning command.")
        try:
            action = ChannelAction(action)
        except ValueError:
            raise ValueError("Invalid tuning command.") from None
        if action == ChannelAction.TUNE:
            if (set(args) != {"channel_number"} or type(args["channel_number"]) is not int
                    or not -(2**31) <= args["channel_number"] < 2**31):
                raise ValueError("Invalid tuning channel.")
            return cls(action, args["channel_number"])
        if args:
            raise ValueError("Unexpected tuning arguments.")
        return cls(action)

    def physical_payload(self):
        if self.action == ChannelAction.TUNE:
            return {"command": "direct", "channel": self.channel_number}
        if self.action == ChannelAction.PREVIOUS:
            return {"command": "previous"}
        return {"command": {ChannelAction.UP: "up", ChannelAction.DOWN: "down"}[self.action],
                "channel": -1}
