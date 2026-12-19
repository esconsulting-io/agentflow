export type ToolUploadExample = {
  readonly filename: string;
  readonly id: string;
  readonly source: string;
  readonly summary: string;
  readonly title: string;
};

const MEMBER_LOOKUP = `/**
 * Look up a studio member by email address.
 *
 * @description Returns the membership tier and join date for one member.
 * @group Data Processing
 * @tags members, lookup
 * @param email The member's email address.
 */
export async function lookup_member(email: string) {
  // Replace this with a call your tenant is allowed to make. Outbound hosts
  // must be declared with @allowNet, as in the outbound-request example.
  const directory: Record<string, { joined: string; tier: string }> = {
    "ana@example.com": { joined: "2024-03-02", tier: "unlimited" },
  };
  const match = directory[email.toLowerCase()];
  if (!match) {
    return { found: false, email };
  }
  return { found: true, email, tier: match.tier, joined_on: match.joined };
}
`;

const STUDIO_OPERATIONS = `/**
 * Summarize class attendance for a studio.
 *
 * @description Counts booked and attended places for one class.
 * @group Agent Capabilities
 * @param class_id The class identifier.
 * @param booked How many places were booked.
 * @param attended How many members attended.
 */
export function summarize_attendance(
  class_id: string,
  booked: number,
  attended: number,
) {
  const rate = booked === 0 ? 0 : Math.round((attended / booked) * 100);
  return { class_id, booked, attended, attendance_rate_percent: rate };
}

/**
 * Cancel a class and notify the members booked onto it.
 *
 * @description Cancels one class. Asks for approval before it runs.
 * @group Agent Capabilities
 * @requireApproval true
 * @param class_id The class identifier.
 * @param reason Why the class is being cancelled.
 */
export async function cancel_class(class_id: string, reason: string) {
  return { class_id, cancelled: true, reason };
}
`;

const OUTBOUND_REQUEST = `/**
 * Read the current status of the booking system.
 *
 * @description Calls the status endpoint and returns its reported state.
 * @group Data Processing
 * @allowNet ["status.example.com"]
 * @param component Which component to report on.
 */
export async function booking_system_status(component: string) {
  const response = await fetch(
    \`https://status.example.com/api/v2/components/\${encodeURIComponent(component)}\`,
  );
  if (!response.ok) {
    return { component, reachable: false, status_code: response.status };
  }
  const body = await response.json();
  return { component, reachable: true, status: body.status ?? "unknown" };
}
`;

export const TOOL_UPLOAD_EXAMPLES: readonly ToolUploadExample[] = [
  {
    filename: "member_lookup.ts",
    id: "member-lookup",
    source: MEMBER_LOOKUP,
    summary: "One tool, typed arguments, no network access.",
    title: "Single tool",
  },
  {
    filename: "studio_operations.ts",
    id: "studio-operations",
    source: STUDIO_OPERATIONS,
    summary: "Two tools in one module; one asks for approval before it runs.",
    title: "Several tools, one with approval",
  },
  {
    filename: "booking_status.ts",
    id: "booking-status",
    source: OUTBOUND_REQUEST,
    summary: "Declares an allowed outbound host with @allowNet.",
    title: "Outbound request",
  },
];

export function getToolUploadExample(
  id: string,
): ToolUploadExample | undefined {
  return TOOL_UPLOAD_EXAMPLES.find((example) => example.id === id);
}
