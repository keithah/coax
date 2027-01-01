export const isAwayCode = code => /^[0-9A-HJKMNP-TV-Z]{8}$/i.test(code.replace(/[\s-]/g, ""));
export const awayWarning = "Only approve if these eight characters match your TV. Never approve a code someone sent you. This TV will have Viewer access only.";

export function approvalMessage(done) {
  return done.away ? `Approved ${done.device_name}. Choose Connect only if the TV shows ${done.away_url}.` :
    `${done.device_name} is linked to ${done.user}. It starts in a few seconds.`;
}
