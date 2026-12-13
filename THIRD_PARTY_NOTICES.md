# Third-Party Notices

`qianji-cli` contains original code by Juns-g and code derived from the
MIT-licensed project listed below. It does not bundle APK files, decompiled
output, official client source, or source code from unlicensed repositories.

## Derived from: BerBai/qianji-mcp v1.1.1

This project started from [`BerBai/qianji-mcp`](https://github.com/BerBai/qianji-mcp)
version 1.1.1 (package `qianji-mcp`), which is MIT-licensed. Most of the
`qianji_cli/` package (client, CLI, MCP server, statistics, session storage,
bundled skill) and the test suite are modifications of that code. Its copyright
and license notice are reproduced in full below and are also retained in
[`LICENSE`](LICENSE).

```text
MIT License

Copyright (c) 2026 BerBai

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Adapted from: ljq29/MCP_qianji (bill image upload)

The bill image upload flow in `qianji_cli/images.py` and
`QianjiClient.upload_bill_images` (upload token with `dt=1`, multipart upload
to Qiniu with `token`/`key`/`file` fields, `_<uuid hex><suffix>` key format,
the 6-image limit and image-key validation rule) is adapted from
[`ljq29/MCP_qianji`](https://github.com/ljq29/MCP_qianji) (`qianji/api/upload.py`
and `qianji/image_upload.py`), which is MIT-licensed. The implementation here
was rewritten for the Python standard library (no PIL, no resizing). Its
copyright and license notice are reproduced in full below.

```text
MIT License

Copyright (c) 2026 ljq29

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Adapted from: Nevery-qiao/qianji-agent (foreign-currency refunds)

The foreign-currency refund model in `QianjiClient.create_refund` (refund amount
kept in the original currency for the refundable cap, destination-account
amount as `money`, `refund2` `currency={ss,sv,ts,tv,bs,bv}` payload) follows
[`Nevery-qiao/qianji-agent`](https://github.com/Nevery-qiao/qianji-agent)
(`qianji_agent/refunds.py`), which is MIT-licensed. The code here is an
independent standard-library implementation. Its copyright and license notice
are reproduced in full below.

```text
MIT License

Copyright (c) 2026 Nevery-qiao

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Behavioral reference: fangzhengjin/qianji-mcp (multi-currency)

The multi-currency helpers (`build_common_curr`, `fx_rescale`, cross-currency
transfer `curr`, stored-money rule for common bills) follow the conversion rules
of `fangzhengjin/qianji-mcp` (`buildCurrencyExtra`, `storedCommonBillMoney`,
`rescaleCurrencyExtra`), MIT-licensed; its notice is reproduced in the section
below.

## Notices carried over from BerBai/qianji-mcp

The upstream project shipped the following third-party notices, which are
preserved here unchanged in substance.

### Behavioral reference: fangzhengjin/qianji-mcp

The upstream project may have used public behavior and interoperability findings
from [`fangzhengjin/qianji-mcp`](https://github.com/fangzhengjin/qianji-mcp) as
a reference. That project is MIT-licensed. Its copyright and license notice are
reproduced below to preserve the required attribution.

```text
MIT License

Copyright (c) 2026 ZhengJin

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

### Research reference only: cloverstd/qianji-bridge

[`cloverstd/qianji-bridge`](https://github.com/cloverstd/qianji-bridge) is a
public research reference. GitHub reported no license for that repository, and
a public repository without a license does not grant permission to copy or
redistribute its source.

Accordingly, this project does not include or derive source code from
`cloverstd/qianji-bridge`. Likewise, it does not include or derive source code
from other unlicensed repositories such as `SIPC/QianJi-CLI`. See
[`PROVENANCE.md`](PROVENANCE.md).

## Qianji service and trademarks

This project is unofficial and is not affiliated with, endorsed by, or licensed
by Qianji. The MIT license applies only to source code the maintainers are
entitled to license. It does not grant any right to the Qianji service, account
access, APIs, trademarks, official assets, or other third-party content.
