import asyncio
from types import SimpleNamespace

from src.core.law import LawCache
from src.core.messaging import SAFE_MENTIONS, chunk_text, send_long
from tests.fakes import CH, FakeBot, FakeChannel, FakeMessage, make_config


def law_bot():
    bot = FakeBot(make_config())
    author = SimpleNamespace(id=1, bot=False)
    base = bot.ch("law_base_precedents")
    for text in ("Статья 1. Государство.", "Статья 2. Граждане."):
        base.history_messages.append(FakeMessage(text, author, base))
    judicial = bot.ch("law_judicial_precedents")
    judicial.history_messages.append(FakeMessage("Прецедент №1.", author, judicial))
    # ещё один канал в категории «право»
    category = SimpleNamespace(id=900, name="📜 право")
    extra = FakeChannel(950, "законы-о-налогах", bot.guild, category)
    extra.history_messages.append(FakeMessage("Налог 5%.", author, extra))
    bot.channels[950] = extra
    bot.guild.text_channels.append(extra)
    return bot


def test_law_order_and_cache():
    bot = law_bot()
    cache = LawCache()

    async def run():
        first = await cache.get(bot, bot.guild.id, bot.config)
        second = await cache.get(bot, bot.guild.id, bot.config)
        return first, second

    first, second = asyncio.run(run())
    assert first is second
    assert bot.ch("law_base_precedents").history_calls == 1  # второй раз — из кэша
    # приоритет: база → судебные → остальные каналы категории; внутри канала — хронологический порядок
    assert first.index("Статья 1") < first.index("Статья 2") < first.index("Прецедент №1") < first.index("Налог 5%")
    assert cache.is_law_channel(bot.config, bot.channels[950])
    assert cache.is_law_channel(bot.config, bot.channels[CH["law_judicial_precedents"]])
    assert not cache.is_law_channel(bot.config, bot.ch("elder_inbox"))

    cache.invalidate(bot.guild.id)
    asyncio.run(cache.get(bot, bot.guild.id, bot.config))
    assert bot.ch("law_base_precedents").history_calls == 2


def test_chunk_text_respects_limit():
    text = ("абзац " * 300 + "\n\n") * 5
    chunks = chunk_text(text, 2000)
    assert all(len(c) <= 2000 for c in chunks)
    assert "".join(chunks).replace(" ", "").replace("\n", "") == text.replace(" ", "").replace("\n", "")


def test_send_long_blocks_mass_mentions():
    ch = FakeChannel(1, "x")
    ref = object()
    sent = asyncio.run(send_long(ch, "@everyone " + "а" * 4500, reference=ref))
    assert len(sent) == 3
    assert all(m.kwargs["allowed_mentions"] is SAFE_MENTIONS for m in sent)
    assert sent[0].kwargs.get("reference") is ref and "reference" not in sent[1].kwargs
    assert SAFE_MENTIONS.everyone is False and SAFE_MENTIONS.roles is False
