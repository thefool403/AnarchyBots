"""AudioPlayer: pumping, pacing, pause/resume, replacement, cancellation."""

from __future__ import annotations

import asyncio

import pytest

from AnarchyBots.live import (
    AudioFormatError,
    AudioFrame,
    AudioOutputError,
    AudioPlayer,
    MockAudioSink,
    PCMSource,
    PlaybackState,
    SilenceSource,
)
from AnarchyBots.live.errors import AudioSourceError
from AnarchyBots.testing.clock import FakeClock

RATE = 8000


class ScriptedSource:
    """A source whose frames/failures are scripted; records how it was closed."""

    def __init__(
        self, frames: int, *, fail_at: int | None = None, block_at: int | None = None
    ) -> None:
        self.sample_rate = RATE
        self.channels = 1
        self._frames = frames
        self._fail_at = fail_at
        self._block_at = block_at
        self.reads = 0
        self.closed = 0
        self.gate = asyncio.Event()

    async def read_frame(self) -> AudioFrame | None:
        if self.reads == self._block_at:
            await self.gate.wait()
        if self.reads == self._fail_at:
            raise AudioSourceError("decoder exploded")
        if self.reads >= self._frames:
            return None
        self.reads += 1
        return AudioFrame(bytes(320), RATE, 1, 160)

    async def aclose(self) -> None:
        self.closed += 1


def make_player(clock: FakeClock, *, paced: bool = False) -> tuple[AudioPlayer, MockAudioSink]:
    sink = MockAudioSink(RATE, 1, paced=paced)
    return AudioPlayer(sink, clock=clock), sink


async def test_plays_every_frame_then_waits_for_playout(clock: FakeClock) -> None:
    player, sink = make_player(clock)
    source = ScriptedSource(5)
    playback = await player.play(source)
    assert player.state is PlaybackState.PLAYING
    assert player.current is source
    result = await playback.wait()
    assert result.completed
    assert not result.stopped
    assert result.error is None
    assert result.frames == 5
    assert sink.frame_count == 5
    assert sink.playout_waits == 1
    assert sink.clear_calls == 0  # a finished track is not flushed
    assert source.closed == 1
    assert player.state is PlaybackState.IDLE
    assert player.current is None
    assert playback.done
    assert playback.result == result


async def test_unpaced_sinks_are_paced_by_the_player_on_its_clock(clock: FakeClock) -> None:
    player, _ = make_player(clock, paced=False)
    playback = await player.play(ScriptedSource(4))
    await playback.wait()
    assert clock.sleeps == [pytest.approx(0.02)] * 4


async def test_paced_sinks_apply_their_own_backpressure(clock: FakeClock) -> None:
    player, sink = make_player(clock, paced=True)
    await (await player.play(ScriptedSource(4))).wait()
    assert clock.sleeps == []
    assert sink.frame_count == 4


async def test_pause_gates_frames_flushes_and_resume_continues() -> None:
    clock = FakeClock(auto_advance=False)
    player, sink = make_player(clock, paced=True)
    source = ScriptedSource(10**9)  # effectively endless
    pumped = asyncio.Event()
    sink.capture_hook = lambda _f: pumped.set() if sink.frame_count >= 3 else None
    playback = await player.play(source)
    await asyncio.wait_for(pumped.wait(), 1)
    player.pause()
    assert player.state is PlaybackState.PAUSED
    assert sink.clear_calls == 1  # silence is immediate
    frozen = sink.frame_count
    await asyncio.sleep(0.05)
    assert sink.frame_count <= frozen + 1  # at most the frame already in flight
    settled = sink.frame_count
    await asyncio.sleep(0.05)
    assert sink.frame_count == settled
    player.pause()  # idempotent
    assert sink.clear_calls == 1
    player.resume()
    assert player.state is PlaybackState.PLAYING
    await asyncio.sleep(0.05)
    assert sink.frame_count > settled
    await player.stop()
    assert (await playback.wait()).stopped
    player.resume()  # no-op when idle


async def test_stop_cancels_closes_source_and_flushes(clock: FakeClock) -> None:
    player, sink = make_player(clock, paced=True)
    source = ScriptedSource(10, block_at=2)
    playback = await player.play(source)
    for _ in range(20):
        await asyncio.sleep(0)
    assert source.reads == 2  # parked inside read_frame
    await player.stop()
    await player.stop()  # idempotent
    result = await playback.wait()
    assert result.stopped
    assert not result.completed
    assert source.closed == 1
    assert sink.clear_calls == 1
    assert player.state is PlaybackState.IDLE


async def test_play_replaces_the_current_playback(clock: FakeClock) -> None:
    player, _ = make_player(clock, paced=True)
    first = ScriptedSource(100, block_at=1)
    second = ScriptedSource(2)
    p1 = await player.play(first)
    for _ in range(10):
        await asyncio.sleep(0)
    p2 = await player.play(second)
    assert (await p1.wait()).stopped
    assert first.closed == 1
    assert (await p2.wait()).completed
    assert player.state is PlaybackState.IDLE


async def test_a_failing_source_reports_the_error_and_the_player_survives(clock: FakeClock) -> None:
    player, sink = make_player(clock, paced=True)
    source = ScriptedSource(10, fail_at=3)
    result = await (await player.play(source)).wait()
    assert not result.completed
    assert isinstance(result.error, AudioSourceError)
    assert result.frames == 3
    assert source.closed == 1
    assert sink.clear_calls == 1
    assert (await (await player.play(ScriptedSource(2))).wait()).completed


async def test_sink_failure_is_reported_as_the_result_error(clock: FakeClock) -> None:
    player, sink = make_player(clock, paced=True)
    sink.fail_next_capture = AudioOutputError("source disposed")
    result = await (await player.play(ScriptedSource(5))).wait()
    assert isinstance(result.error, AudioOutputError)
    assert not result.completed


async def test_format_mismatch_is_refused_and_the_source_closed(clock: FakeClock) -> None:
    player, _ = make_player(clock)
    wrong = PCMSource(bytes(640), sample_rate=16_000)
    with pytest.raises(AudioFormatError, match="published track"):
        await player.play(wrong)
    assert await wrong.read_frame() is None  # closed
    stereo = SilenceSource(0.1, sample_rate=RATE, channels=2)
    with pytest.raises(AudioFormatError):
        await player.play(stereo)


async def test_closed_player_refuses_new_playback(clock: FakeClock) -> None:
    player, _ = make_player(clock)
    source = ScriptedSource(1)
    await player.aclose()
    with pytest.raises(AudioOutputError, match="closed"):
        await player.play(source)
    assert source.closed == 1


async def test_cancelling_the_waiter_does_not_stop_the_playback(clock: FakeClock) -> None:
    player, _ = make_player(clock, paced=True)
    source = ScriptedSource(5, block_at=2)
    playback = await player.play(source)
    waiter = asyncio.create_task(playback.wait())
    for _ in range(10):
        await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert not playback.done
    source.gate.set()
    assert (await playback.wait()).completed


async def test_done_callbacks_receive_the_result(clock: FakeClock) -> None:
    player, _ = make_player(clock)
    playback = await player.play(ScriptedSource(2))
    seen: list[object] = []
    playback.add_done_callback(seen.append)
    await playback.wait()
    await asyncio.sleep(0)
    assert len(seen) == 1
    assert playback.result is not None
    assert seen[0] is playback.result


async def test_stop_while_the_caller_is_cancelled_propagates_cancellation(clock: FakeClock) -> None:
    player, _ = make_player(clock, paced=True)
    await player.play(ScriptedSource(100, block_at=1))
    for _ in range(10):
        await asyncio.sleep(0)
    stopper = asyncio.create_task(player.stop())
    await asyncio.sleep(0)
    stopper.cancel()
    with pytest.raises((asyncio.CancelledError, BaseException)):
        await stopper
    await player.stop()  # a later stop still cleans up
    assert player.state is PlaybackState.IDLE


async def test_stopping_before_the_pump_ever_ran_still_resolves_and_closes(
    clock: FakeClock,
) -> None:
    """Regression: a task cancelled before its first step never runs its ``finally``; stop() must do the
    cleanup itself or ``Playback.wait()`` would hang forever and the source would leak."""
    player, sink = make_player(clock)
    source = ScriptedSource(5)
    playback = await player.play(source)
    await player.stop()  # the pump task exists but has not executed a single step
    result = await asyncio.wait_for(playback.wait(), 1)
    assert result.stopped
    assert not result.completed
    assert result.frames == 0
    assert source.closed == 1
    assert sink.clear_calls == 1
    assert player.state is PlaybackState.IDLE
    assert player.current is None


async def test_replacing_before_the_pump_ever_ran_resolves_the_first_playback(
    clock: FakeClock,
) -> None:
    player, _ = make_player(clock)
    first_source, second_source = ScriptedSource(5), ScriptedSource(2)
    first = await player.play(first_source)
    second = await player.play(second_source)  # cancels `first` before it started
    assert (await asyncio.wait_for(first.wait(), 1)).stopped
    assert first_source.closed == 1
    assert (await asyncio.wait_for(second.wait(), 1)).completed


async def test_closing_before_the_pump_ever_ran(clock: FakeClock) -> None:
    player, _ = make_player(clock)
    source = ScriptedSource(5)
    playback = await player.play(source)
    await player.aclose()
    assert (await asyncio.wait_for(playback.wait(), 1)).stopped
    assert source.closed == 1
