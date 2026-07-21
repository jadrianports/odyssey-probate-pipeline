// D-27: API errors surface inline where the action happened, showing the
// server's own `detail` message -- never a global toast. D-24's sibling
// rule: a server string is always rendered as a text node (React's default
// child-text escaping), never via dangerouslySetInnerHTML, regardless of
// what the server sends.

export interface InlineErrorProps {
  message: string;
}

export function InlineError({ message }: InlineErrorProps) {
  return (
    <p role="alert" className="text-sm font-normal text-red-600">
      {message}
    </p>
  );
}
