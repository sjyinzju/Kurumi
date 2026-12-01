"""Collect dated tariff and trade-policy articles from the Ministry of Finance."""

from acquire_cn_m3_public_news import ARCHIVES, Archive, main

for name in ("zhengcefabu", "zhengcejiedu"):
    path = f"/gzdt/{name}/"
    ARCHIVES[f"mof-{name}"] = Archive(
        f"https://gss.mof.gov.cn{path}",
        "MOF-trade",
        path + r"\d{6}/t\d{8}_\d+\.htm",
        ".my_doccontent",
        "h1, h2",
        ".box_content",
        extension="htm",
    )


if __name__ == "__main__":
    main()
