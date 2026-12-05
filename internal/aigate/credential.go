package aigate

import (
	"errors"
	"regexp"
)

// The model credential is not ctg's: agentd, the host's shared Claude runtime, holds it (one subscription token
// for ctg, 影库 and 书库) and sends every model call through the residential proxy. ctg neither stores nor sends
// one; the worker reports what agentd holds (kind, last 4) for the status page.

// credSetting is where versions before agentd stored the credential; New removes a leftover one.
const credSetting = "ai.credential"

// ErrCredentialManaged answers the old credential routes.
var ErrCredentialManaged = errors.New("AI 凭证由 agentd 统一管理（服务器上的共享 Claude 运行时），不在 ctg 里设置")

// anthropicKeyRe finds Anthropic keys and tokens in a text.
var anthropicKeyRe = regexp.MustCompile(`sk-ant-[a-z0-9]+-[A-Za-z0-9_\-]{8,}`)

// scrub removes Anthropic keys from a text (defence in depth: a worker error may echo one).
func scrub(text string) string { return anthropicKeyRe.ReplaceAllString(text, "***") }
