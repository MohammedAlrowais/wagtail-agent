/* A small, safe Markdown renderer for the assistant's answers.
 *
 * Everything is HTML-escaped first; only headings, paragraphs, lists, tables,
 * code, bold, italics and links are rendered. Links must be http(s), mailto
 * or start with "/" (admin links), so model output can't inject scripts.
 */
(function () {
    "use strict";

    function escapeHtml(text) {
        return text
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#39;");
    }

    function safeUrl(url) {
        const value = url.trim();
        // Browsers read a backslash as "/": "/\evil.example" would be another site.
        if (/^(https?:\/\/|mailto:|\/(?!\/))/i.test(value) && !value.includes("\\")) return value;
        return null;
    }

    function isExternal(href) {
        if (!/^https?:/i.test(href)) return false;
        try {
            return new URL(href, window.location.href).origin !== window.location.origin;
        } catch (error) {
            return true;
        }
    }

    function inline(text) {
        // `code` first, kept aside so its content isn't formatted; links' tags too, so their
        // addresses aren't.
        const codes = [];
        const links = [];
        let html = escapeHtml(text.replace(/[\u0000\u0001]/g, "")).replace(/`([^`\n]+)`/g, (_, code) => {
            codes.push(code);
            return `\u0000${codes.length - 1}\u0000`;
        });
        html = html.replace(/\[([^\]\n]+)\]\(([^)\s]+)\)/g, (match, label, url) => {
            const href = safeUrl(url.replace(/&amp;/g, "&"));
            if (!href) return label;
            const external = isExternal(href) ? ' target="_blank" rel="noopener noreferrer"' : "";
            links.push(`<a href="${escapeHtml(href)}"${external}>`);
            return `\u0001${links.length - 1}\u0001${label}</a>`;
        });
        html = html
            .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
            .replace(/(^|[^*\w])\*([^*\n]+)\*(?!\w)/g, "$1<em>$2</em>")
            .replace(/(^|[^_\w])_([^_\n]+)_(?!\w)/g, "$1<em>$2</em>");
        return html
            .replace(/\u0001(\d+)\u0001/g, (_, i) => links[Number(i)])
            .replace(/\u0000(\d+)\u0000/g, (_, i) => `<code>${codes[Number(i)]}</code>`);
    }

    function isTableRow(line) {
        return /^\s*\|.*\|\s*$/.test(line);
    }

    function cells(line) {
        return line.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
    }

    function render(source) {
        const lines = (source || "").replace(/\r\n?/g, "\n").split("\n");
        const out = [];
        let i = 0;
        while (i < lines.length) {
            const line = lines[i];
            if (/^```/.test(line)) {
                const code = [];
                i += 1;
                while (i < lines.length && !/^```/.test(lines[i])) code.push(lines[i++]);
                i += 1;
                out.push(`<pre><code>${escapeHtml(code.join("\n"))}</code></pre>`);
                continue;
            }
            const heading = line.match(/^(#{1,4})\s+(.*)$/);
            if (heading) {
                const level = Math.min(heading[1].length + 2, 6);
                out.push(`<h${level}>${inline(heading[2])}</h${level}>`);
                i += 1;
                continue;
            }
            if (isTableRow(line) && i + 1 < lines.length && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1])) {
                const head = cells(line);
                i += 2;
                const rows = [];
                while (i < lines.length && isTableRow(lines[i])) rows.push(cells(lines[i++]));
                out.push(
                    "<table><thead><tr>" +
                        head.map((c) => `<th>${inline(c)}</th>`).join("") +
                        "</tr></thead><tbody>" +
                        rows.map((r) => "<tr>" + r.map((c) => `<td>${inline(c)}</td>`).join("") + "</tr>").join("") +
                        "</tbody></table>",
                );
                continue;
            }
            if (/^\s*([-*]|\d+[.)])\s+/.test(line)) {
                const ordered = /^\s*\d+[.)]\s+/.test(line);
                const items = [];
                while (i < lines.length && /^\s*([-*]|\d+[.)])\s+/.test(lines[i])) {
                    items.push(lines[i].replace(/^\s*([-*]|\d+[.)])\s+/, ""));
                    i += 1;
                }
                const tag = ordered ? "ol" : "ul";
                out.push(`<${tag}>${items.map((item) => `<li>${inline(item)}</li>`).join("")}</${tag}>`);
                continue;
            }
            if (!line.trim()) {
                i += 1;
                continue;
            }
            const paragraph = [];
            while (
                i < lines.length &&
                lines[i].trim() &&
                !/^```|^#{1,4}\s|^\s*([-*]|\d+[.)])\s+/.test(lines[i]) &&
                !isTableRow(lines[i])
            ) {
                paragraph.push(inline(lines[i++]));
            }
            out.push(`<p>${paragraph.join("<br>")}</p>`);
        }
        return out.join("");
    }

    window.wagtailAgentMarkdown = { render, escapeHtml };
})();
