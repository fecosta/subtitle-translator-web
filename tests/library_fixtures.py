"""A disposable library exercising every CLI coverage category and skip rule."""

from __future__ import annotations

from pathlib import Path

from .helpers import fake_video, stream, write_srt


def build_movies(root: Path) -> None:
    def movie(folder: str, stem: str, subs: list[str], streams=None, ext: str = ".mkv") -> None:
        directory = root / folder
        fake_video(directory / f"{stem}{ext}", streams)
        for sub in subs:
            write_srt(directory / sub)

    movie("Brazil (2001)", "Brazil", ["Brazil.pt-BR.srt", "Brazil.en.srt"])
    movie("Generic (2002)", "Generic", ["Generic.por.srt", "Generic.en.srt"])
    movie(
        "English Only (2003)", "English Only", ["English Only.en.srt"], [stream(2, "subrip", "eng")]
    )
    movie("Unlabeled (2004)", "Unlabeled", ["Unlabeled.srt"])
    movie(
        "Forced Only (2005)",
        "Forced Only",
        ["Forced Only.en.forced.srt"],
        [
            stream(2, "subrip", "eng", forced=True),
            stream(3, "ass", "eng"),
            stream(4, "subrip", "eng"),
        ],
    )
    movie(
        "Nothing (2006)",
        "Nothing",
        [],
        [stream(2, "hdmv_pgs_subtitle", "eng"), stream(3, "subrip", "spa")],
    )
    movie(
        "Embedded (2007)",
        "Embedded",
        [],
        [
            stream(2, "hdmv_pgs_subtitle", "eng"),
            stream(3, "ass", "eng", title="Signs"),
            stream(4, "subrip", "eng", title="SDH", hi=False),
            stream(5, "subrip", "eng"),
            stream(6, "subrip", None),
        ],
    )
    movie("Two English (2008)", "Two English", ["Two English.en.srt", "Two English.eng.srt"])
    movie("Variant PT (2009)", "Variant PT", ["Variant PT.en.srt", "Variant PT.pt-BR.forced.srt"])
    movie("Has Output (2010)", "Has Output", ["Has Output.eng.srt", "Has Output.pt-br.srt"])
    movie("Probe Error (2011)", "Probe Error", [])
    (root / "Probe Error (2011)" / "Probe Error.mkv").write_text('{"error": "corrupt"}')
    movie("Mp4 (2012)", "Mp4", ["Mp4.EN.srt"], [stream(1, "mov_text", "en")], ext=".mp4")
    movie("Unknown Codec (2013)", "Unknown Codec", [], [stream(2, "weird_codec", "eng")])
    movie("Sdh Only (2014)", "Sdh Only", ["Sdh Only.en.sdh.srt"])

    # Ambiguous: a legacy "Movie.eng.pt-BR" subtitle matches two video stems.
    directory = root / "Ambiguous (2015)"
    fake_video(directory / "Ambiguous.mkv")
    fake_video(directory / "Ambiguous.eng.mkv")
    write_srt(directory / "Ambiguous.eng.pt-BR.srt")


def build_tv(root: Path) -> None:
    season = root / "Parks and Recreation" / "Season 05"
    for number in range(1, 5):
        stem = f"Parks.and.Recreation.S05E{number:02d}.720p"
        fake_video(season / f"{stem}.mkv", [stream(2, "subrip", "eng")])
        if number == 1:
            write_srt(season / f"{stem}.en.srt")
            write_srt(season / f"{stem}.pt-BR.srt")
        elif number == 2:
            write_srt(season / f"{stem}.en.srt")
        elif number == 3:
            write_srt(season / f"{stem}.en.forced.srt")
    other = root / "Toast of London" / "Season 1"
    fake_video(other / "Toast of London - 1x01 - Addiction.mkv")
    write_srt(other / "Toast of London - 1x01 - Addiction.eng.srt")
    specials = root / "Toast of London" / "Specials"
    fake_video(specials / "Toast Special.mkv")
