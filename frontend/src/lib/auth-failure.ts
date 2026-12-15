const invalidCodes = new Set([
  "bad_jwt", "invalid_jwt", "jwt_expired", "session_not_found", "session_expired", "refresh_token_not_found",
  "refresh_token_already_used", "no_authorization",
]);

export function isInvalidSession(error: unknown) {
  if (!error || typeof error !== "object") return false;
  return ("name" in error && error.name === "AuthSessionMissingError") ||
    ("status" in error && error.status === 401) ||
    ("code" in error && typeof error.code === "string" && invalidCodes.has(error.code));
}
