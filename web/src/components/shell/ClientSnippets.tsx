import { CodeBlock } from '@/components/ui/CodeBlock';
import { Tabs } from '@/components/ui/Tabs';
import { gatewayBaseUrl } from '@/lib/gateway';

/**
 * Copy-ready client code. The key is read from the KEYLADDER_API_KEY environment variable — snippets
 * never embed a key, so copying them can't leak one.
 */
export function ClientSnippets({
  model = 'auto',
  label = 'Client code',
}: {
  model?: string;
  label?: string;
}) {
  const base = gatewayBaseUrl();
  const python = `from openai import OpenAI
import os

client = OpenAI(base_url="${base}", api_key=os.environ["KEYLADDER_API_KEY"])
resp = client.chat.completions.create(
    model="${model}",
    messages=[{"role": "user", "content": "Hello from Keyladder"}],
)
print(resp.choices[0].message.content)`;
  const js = `import OpenAI from "openai";

const client = new OpenAI({ baseURL: "${base}", apiKey: process.env.KEYLADDER_API_KEY });
const resp = await client.chat.completions.create({
  model: "${model}",
  messages: [{ role: "user", content: "Hello from Keyladder" }],
});
console.log(resp.choices[0].message.content);`;
  const curl = `curl ${base}/chat/completions \\
  -H "Authorization: Bearer $KEYLADDER_API_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"model": "${model}", "messages": [{"role": "user", "content": "Hello from Keyladder"}]}'`;
  return (
    <Tabs
      label={label}
      items={[
        {
          value: 'python',
          label: 'Python',
          content: <CodeBlock code={python} language="python" label="Python example" />,
        },
        {
          value: 'js',
          label: 'JavaScript',
          content: <CodeBlock code={js} language="javascript" label="JavaScript example" />,
        },
        {
          value: 'curl',
          label: 'curl',
          content: <CodeBlock code={curl} language="bash" label="curl example" />,
        },
      ]}
    />
  );
}
