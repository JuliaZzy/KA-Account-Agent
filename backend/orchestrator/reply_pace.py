"""决定增长中的正文什么时候值得写一条 run.reply_updated。

模型每来一个片段都会回调。片段往往只有几个字，逐条入库会把累计全文重复写几十次。
这里只决定「写不写」：换了 generation_id、距上次已满 300ms、或又多了 200 字，才写。
空字符串不归这里管，调用方仍立刻改 output_json、不追加事件。
"""

from __future__ import annotations

REPLY_INTERVAL_S = 0.3
REPLY_CHAR_STEP = 200


class ReplyPace:
    """一次 ANSWER 里的节流状态。同一个 worker 处理这一段流，状态放在闭包里即可。"""

    def __init__(self) -> None:
        self.generation_id: str | None = None
        self.text = ""
        self.seen = False
        self.at = 0.0

    def allow(self, text: str, generation_id: str | None, now: float) -> bool:
        """这一段是否要落成事件。now 用 time.monotonic 的秒。"""
        if not self.seen or generation_id != self.generation_id:
            return True
        if len(text) - len(self.text) >= REPLY_CHAR_STEP:
            return True
        return now - self.at >= REPLY_INTERVAL_S

    def already(self, text: str, generation_id: str | None) -> bool:
        """完成时再写一次。和上次写下的全文相同就不必重复一行。"""
        return self.seen and self.generation_id == generation_id and self.text == text

    def mark(self, text: str, generation_id: str | None, now: float) -> None:
        self.generation_id = generation_id
        self.text = text
        self.at = now
        self.seen = True

    def cleared(self, generation_id: str | None) -> None:
        """空字符串清掉页面上的旧字之后，下一段必须马上写，不能卡在窗口里。"""
        self.generation_id = generation_id
        self.text = ""
        self.seen = False
        self.at = 0.0
