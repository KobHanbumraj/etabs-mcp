# Third-party notices

## david-mamani/etabs-mcp (MIT)

`src/etabs_mcp/etabs_client/oapi_index.py` adapts the type-library reader of
`build_api_index_typelib.py` from https://github.com/david-mamani/etabs-mcp
(file blob 60043a4df73707054c6337ee5ba2060d28277700), itself based on
https://github.com/Shekh-Muhsen/ETABS-MCP. Used under the MIT License:

```text
MIT License

Copyright (c) 2026 Shekh-Muhsen (original work: https://github.com/Shekh-Muhsen/ETABS-MCP)
Copyright (c) 2026 David Mamani (modifications)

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

## rclab-auth/csi-mcp (MIT)

`src/etabs_mcp/etabs_client/oapi_docs.py` follows the approach of
`common/csi_docs.py` from https://github.com/rclab-auth/csi-mcp: decompile the
user's own installed API help file with the Windows help viewer
(`hh.exe -decompile`) and cache per-function texts. The code in this package was
written separately; the idea is credited to csi-mcp, MIT License, Copyright (c)
2026 Vassilis K. Papanikolaou, Aristotle University of Thessaloniki.

No CSI documentation is distributed with this package. The help file
(`CSI API ETABS v1.chm`) is read from the user's ETABS installation at run time.
