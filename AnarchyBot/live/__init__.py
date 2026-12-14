"""Community live rooms and audio publishing (community bots only).

Optional pieces: ``pip install "anarchy-bot-sdk[live]"`` adds LiveKit; FFmpeg (a system program) is
only needed to decode non-WAV files. Importing this package never imports LiveKit.
"""

from __future__ import annotations

from AnarchyBot.live.adapter import AdapterFactory, DisconnectCallback, LiveAPI, RtcAdapter
from AnarchyBot.live.audio import (
    AudioFrame,
    AudioSink,
    AudioSource,
    LocalFileSource,
    PCMSource,
    QueueSource,
    SilenceSource,
    ToneSource,
    WavFileSource,
    frame_samples,
    slice_pcm,
    validate_local_audio_path,
)
from AnarchyBot.live.errors import (
    AudioFormatError,
    AudioOutputError,
    AudioSourceError,
    FFmpegError,
    FFmpegNotFoundError,
    GrantExpiredError,
    InvalidRoomTransitionError,
    PlaylistFullError,
    RejoinCooldownError,
    RoomInterruptedError,
    RoomLimitError,
    RoomNotReadyError,
    RoomReadyTimeoutError,
    RoomSessionClosedError,
    RtcConnectionError,
)
from AnarchyBot.live.ffmpeg import FFmpegSource, build_ffmpeg_args, find_ffmpeg
from AnarchyBot.live.grants import GrantLease
from AnarchyBot.live.livekit_adapter import LiveKitAdapter
from AnarchyBot.live.manager import LiveRoomManager
from AnarchyBot.live.mock_adapter import MockAudioSink, MockLiveAPI, MockRtcAdapter
from AnarchyBot.live.player import (
    AudioPlayer,
    Playback,
    PlaybackController,
    PlaybackResult,
    PlaybackState,
)
from AnarchyBot.live.playlist import LoopMode, PlaybackQueue, PlaylistRunner, QueueItem
from AnarchyBot.live.session import LiveRoomSession
from AnarchyBot.live.state import (
    ACTIVE_STATES,
    ALLOWED_TRANSITIONS,
    CONNECTED_STATES,
    JOINABLE_STATES,
    RoomState,
    RoomStateMachine,
    Transition,
)

__all__ = [
    "ACTIVE_STATES",
    "ALLOWED_TRANSITIONS",
    "CONNECTED_STATES",
    "JOINABLE_STATES",
    "AdapterFactory",
    "AudioFormatError",
    "AudioFrame",
    "AudioOutputError",
    "AudioPlayer",
    "AudioSink",
    "AudioSource",
    "AudioSourceError",
    "DisconnectCallback",
    "FFmpegError",
    "FFmpegNotFoundError",
    "FFmpegSource",
    "GrantExpiredError",
    "GrantLease",
    "InvalidRoomTransitionError",
    "LiveAPI",
    "LiveKitAdapter",
    "LiveRoomManager",
    "LiveRoomSession",
    "LocalFileSource",
    "LoopMode",
    "MockAudioSink",
    "MockLiveAPI",
    "MockRtcAdapter",
    "PCMSource",
    "Playback",
    "PlaybackController",
    "PlaybackQueue",
    "PlaybackResult",
    "PlaybackState",
    "PlaylistFullError",
    "PlaylistRunner",
    "QueueItem",
    "QueueSource",
    "RejoinCooldownError",
    "RoomInterruptedError",
    "RoomLimitError",
    "RoomNotReadyError",
    "RoomReadyTimeoutError",
    "RoomSessionClosedError",
    "RoomState",
    "RoomStateMachine",
    "RtcAdapter",
    "RtcConnectionError",
    "SilenceSource",
    "ToneSource",
    "Transition",
    "WavFileSource",
    "build_ffmpeg_args",
    "find_ffmpeg",
    "frame_samples",
    "slice_pcm",
    "validate_local_audio_path",
]
