"""正文节流：300ms 或新增 200 字才写，完成时补上最后一次。"""

from backend.orchestrator.reply_pace import REPLY_CHAR_STEP, REPLY_INTERVAL_S, ReplyPace


def test_a_new_generation_writes_immediately():
    pace = ReplyPace()
    assert pace.allow("Hello", "gen-1", 0.0)
    pace.mark("Hello", "gen-1", 0.0)
    assert not pace.allow("Hello there", "gen-1", 0.1)
    assert pace.allow("Hi", "gen-2", 0.1)


def test_two_hundred_new_characters_write_inside_the_window():
    pace = ReplyPace()
    pace.mark("x", "gen-1", 0.0)
    short = "x" + "y" * (REPLY_CHAR_STEP - 1)
    assert not pace.allow(short, "gen-1", 0.1)
    long = "x" + "y" * REPLY_CHAR_STEP
    assert pace.allow(long, "gen-1", 0.1)


def test_the_time_window_writes_a_short_chunk():
    pace = ReplyPace()
    pace.mark("Hello", "gen-1", 0.0)
    assert not pace.allow("Hello!", "gen-1", REPLY_INTERVAL_S - 0.01)
    assert pace.allow("Hello!", "gen-1", REPLY_INTERVAL_S)


def test_the_final_flush_skips_a_text_already_written():
    pace = ReplyPace()
    pace.mark("Hello there friend", "gen-1", 1.0)
    assert pace.already("Hello there friend", "gen-1")
    assert not pace.already("Hello there friend.", "gen-1")
    assert not pace.already("Hello there friend", "gen-2")


def test_clearing_the_reply_lets_the_next_chunk_through():
    pace = ReplyPace()
    pace.mark("Hello", "gen-1", 0.0)
    pace.cleared("gen-1")
    assert pace.allow("H", "gen-1", 0.01)
