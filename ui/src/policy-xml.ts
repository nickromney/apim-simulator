// Reads policy XML for the editor: colours and the first structural mistake. It follows app/policy_rawxml.py,
// where an expression that starts an attribute value or an element's text need not be XML-escaped.

export type TokenKind = "text" | "comment" | "tag" | "attribute" | "string" | "expression";
export type Token = { kind: TokenKind; text: string };
export type PolicyProblem = { line: number; message: string };

function skipQuoted(text: string, start: number): number {
  if (text.startsWith("&quot;", start)) {
    const end = text.indexOf("&quot;", start + 6);
    return end < 0 ? text.length : end + 6;
  }
  const verbatim = text[start] === "@";
  const quote = verbatim ? text[start + 1] : text[start];
  let index = start + (verbatim ? 2 : 1);
  while (index < text.length) {
    if (verbatim && text[index] === quote && text[index + 1] === quote) index += 2;
    else if (!verbatim && text[index] === "\\") index += 2;
    else if (text[index] === quote) return index + 1;
    else index += 1;
  }
  return text.length;
}

function isExpression(text: string, index: number): boolean {
  return text[index] === "@" && (text[index + 1] === "(" || text[index + 1] === "{");
}

function expressionEnd(text: string, at: number): number {
  const open = text[at + 1];
  const close = open === "(" ? ")" : "}";
  let depth = 0;
  let index = at + 1;
  while (index < text.length) {
    const char = text[index];
    if (char === '"' || char === "'" || text.startsWith("&quot;", index) || text.startsWith('@"', index)) {
      index = skipQuoted(text, index);
      continue;
    }
    if (char === open) depth += 1;
    else if (char === close && --depth === 0) return index + 1;
    index += 1;
  }
  return text.length;
}

function endOf(text: string, terminator: string, from: number): number {
  const end = text.indexOf(terminator, from);
  return end < 0 ? text.length : end + terminator.length;
}

type Scan = { tokens: Token[]; problem: PolicyProblem | null };

export function scanPolicy(xml: string): Scan {
  const tokens: Token[] = [];
  const open: { name: string; at: number }[] = [];
  let problem: PolicyProblem | null = null;
  const push = (kind: TokenKind, from: number, to: number) => {
    if (to > from) tokens.push({ kind, text: xml.slice(from, to) });
  };
  const complain = (at: number, message: string) => {
    problem ??= { line: xml.slice(0, at).split("\n").length, message };
  };

  const scanTag = (start: number): number => {
    const head = /^<(\/?)([A-Za-z_][\w:.-]*)/.exec(xml.slice(start, start + 200));
    if (!head) {
      complain(start, "A < here does not start an element. Write it as &lt;");
      push("text", start, start + 1);
      return start + 1;
    }
    const [opening, slash, name] = head;
    let index = start + opening.length;
    push("tag", start, index);
    while (index < xml.length && xml[index] !== ">") {
      const char = xml[index];
      if (char === '"' || char === "'") {
        let end = index + 1;
        if (isExpression(xml, end)) {
          end = expressionEnd(xml, end);
          push("string", index, index + 1);
          push("expression", index + 1, end);
          const close = endOf(xml, char, end);
          push("string", end, close);
          index = close;
        } else {
          end = endOf(xml, char, end);
          if (xml.slice(index, end).includes("<")) complain(index, `A quote in <${slash}${name}> is not closed`);
          push("string", index, end);
          index = end;
        }
        continue;
      }
      if (char === "<") {
        complain(start, `<${slash}${name} has no closing >`);
        return index;
      }
      const run = /^(?:[\w:.-]+|[\s=/]+|[\s\S])/.exec(xml.slice(index, index + 400))?.[0] ?? char;
      push(/^[\w:.-]/.test(run) ? "attribute" : "tag", index, index + run.length);
      index += run.length;
    }
    if (index >= xml.length) {
      complain(start, `<${slash}${name} has no closing >`);
      return index;
    }
    push("tag", index, index + 1);
    if (slash) {
      const last = open.pop();
      if (!last) complain(start, `</${name}> has no opening tag`);
      else if (last.name !== name) complain(start, `</${name}> closes <${last.name}>, which is still open`);
    } else if (xml[index - 1] !== "/") open.push({ name, at: start });
    return index + 1;
  };

  let index = 0;
  let atTextStart = false;
  while (index < xml.length) {
    if (xml.startsWith("<!--", index) || xml.startsWith("<![CDATA[", index) || xml.startsWith("<?", index)) {
      const comment = xml.startsWith("<!--", index);
      const end = endOf(xml, comment ? "-->" : xml.startsWith("<?", index) ? "?>" : "]]>", index);
      push(comment ? "comment" : "text", index, end);
      index = end;
    } else if (xml[index] === "<") {
      index = scanTag(index);
      atTextStart = true;
    } else if (atTextStart && isExpression(xml, index)) {
      const end = expressionEnd(xml, index);
      push("expression", index, end);
      index = end;
      atTextStart = false;
    } else {
      let end = index;
      while (end < xml.length && xml[end] !== "<" && !(atTextStart && isExpression(xml, end))) {
        if (!/\s/.test(xml[end])) atTextStart = false;
        end += 1;
      }
      push("text", index, end);
      index = end;
    }
  }
  const unclosed = open.at(-1);
  if (unclosed) complain(unclosed.at, `<${unclosed.name}> is never closed`);
  return { tokens, problem };
}
