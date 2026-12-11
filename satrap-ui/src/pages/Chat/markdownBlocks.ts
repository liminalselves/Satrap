const LIST_ITEM_RE = /^\s{0,3}(?:[-*+]|\d+[.)])\s+/;
const QUOTE_LINE_RE = /^\s{0,3}>/;
const INDENTED_CONTINUATION_RE = /^(?: {2,}|\t)/;
const REF_LINK_DEF_RE = /^\s{0,3}\[[^\]]+\]:/m;
const FOOTNOTE_RE = /\[\^[^\]]+\]/;
const BACKTICK_FENCE_OPEN_RE = /^\s{0,3}(`{3,})[^`]*$/;
const TILDE_FENCE_OPEN_RE = /^\s{0,3}(~{3,})/;
const FENCE_CLOSE_RE = /^\s{0,3}(`+|~+)\s*$/;
const MATH_FENCE_RE = /^\s{0,3}\$\$\s*$/;

export function hasMathSyntax(content: string): boolean {
  return content.includes('$');
}

/**
 * 将流式 Markdown 拆分为已闭合的稳定前序块与当前活跃尾块:
 * - 含引用链接定义或脚注时回退整段解析, 避免跨块引用失效
 * - 围栏代码块与 $$ 公式块内部遇到空行不拆分
 */
export function splitStreamingMarkdownBlocks(content: string): { stable: string[]; tail: string } {
  if (!content || REF_LINK_DEF_RE.test(content) || FOOTNOTE_RE.test(content)) {
    return { stable: [], tail: content };
  }
  const lines = content.split('\n');
  const stable: string[] = [];
  let blockStart = 0;
  let fence: { char: '`' | '~'; len: number } | null = null;
  let inMathBlock = false;
  let lastNonBlank = '';
  let blockHasList = false;

  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i];
    if (fence) {
      const closeMatch = line.match(FENCE_CLOSE_RE);
      if (closeMatch && closeMatch[1][0] === fence.char && closeMatch[1].length >= fence.len) {
        fence = null;
      }
      if (line.trim() !== '') lastNonBlank = line;
      continue;
    }
    if (inMathBlock) {
      if (MATH_FENCE_RE.test(line)) inMathBlock = false;
      if (line.trim() !== '') lastNonBlank = line;
      continue;
    }

    const backtickOpen = line.match(BACKTICK_FENCE_OPEN_RE);
    if (backtickOpen) {
      fence = { char: '`', len: backtickOpen[1].length };
      lastNonBlank = line;
      continue;
    }
    const tildeOpen = line.match(TILDE_FENCE_OPEN_RE);
    if (tildeOpen) {
      fence = { char: '~', len: tildeOpen[1].length };
      lastNonBlank = line;
      continue;
    }
    if (MATH_FENCE_RE.test(line)) {
      inMathBlock = true;
      lastNonBlank = line;
      continue;
    }

    if (line.trim() === '') {
      if (!lastNonBlank) continue;
      let nextIdx = -1;
      for (let j = i + 1; j < lines.length; j += 1) {
        if (lines[j].trim() !== '') {
          nextIdx = j;
          break;
        }
      }
      if (nextIdx === -1) break;
      const nextLine = lines[nextIdx];
      const keepTogether = INDENTED_CONTINUATION_RE.test(nextLine)
        || (blockHasList && LIST_ITEM_RE.test(nextLine))
        || (QUOTE_LINE_RE.test(lastNonBlank) && QUOTE_LINE_RE.test(nextLine));
      if (!keepTogether) {
        stable.push(lines.slice(blockStart, i).join('\n'));
        blockStart = nextIdx;
        lastNonBlank = '';
        blockHasList = false;
        i = nextIdx - 1;
      }
      continue;
    }

    lastNonBlank = line;
    if (LIST_ITEM_RE.test(line)) blockHasList = true;
  }

  return {
    stable,
    tail: lines.slice(blockStart).join('\n'),
  };
}
