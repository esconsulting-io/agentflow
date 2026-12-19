export interface AgentAppearance { icon: string; iconColor: string | null }

export const iconColors: Readonly<Record<string, string>> = {
  blue: '#4285F4', green: '#34B679', red: '#D51600', yellow: '#F6BF26',
  gray: '#616161', purple: '#8E24AA', indigo: '#3F51B4', orange: '#EF6C00',
};

const crew = new Map([
  ['crew-lead', 'Lead'], ['crew-think', 'Think'], ['crew-know', 'Know'], ['crew-act', 'Act'],
  ['crew-protect', 'Protect'], ['crew-measure', 'Measure'], ['crew-under-the-hood', 'Under the Hood'],
]);
const services = new Map([
  ['google_drive', 'google-drive'], ['gmail', 'gmail'], ['google_calendar', 'google-calendar'],
  ['salesforce', 'salesforce'], ['snowflake_brand', 'snowflake'], ['python_brand', 'python'], ['slack', 'slack'],
]);
export function bundledIcon(value?: string | null) {
  const file = value && (crew.has(value) ? value : services.get(value));
  return file ? `/agent-icons/${file}.svg` : null;
}

export const agentIconOptions = [
  ...Array.from(crew, ([value, label]) => ({ value, label: `Crew: ${label}`, group: 'AgentFlow Crew' })),
  ...[
    ['sparkles', 'Sparkles'], ['cpu_chip', 'AI agent'], ['artificial-intelligence', 'Artificial intelligence'],
    ['view_column', 'Workflow'], ['wrench_screwdriver', 'Tool'], ['insights', 'Idea'],
    ['magnifying_glass', 'Search'], ['document_text', 'Document text'], ['article', 'Article'],
    ['document_magnifying_glass', 'Document search'], ['book', 'Book'], ['database', 'Database'],
    ['table_cells', 'Table'], ['folder', 'Folder'], ['cloud', 'Cloud'], ['globe_alt', 'Web'],
    ['calendar', 'Calendar'], ['bell_alert', 'Alert'], ['check_circle', 'Success'], ['x_circle', 'Error'],
    ['warning', 'Warning'], ['progress-circle-3-of-4', 'Sync'], ['clock', 'Time'], ['play', 'Run'],
    ['pause', 'Pause'], ['queue_list', 'Queue'], ['code_bracket', 'Code'], ['chat_bubble_left_right', 'Conversation'],
    ['user', 'User'], ['building_office', 'Company'], ['link', 'Link'], ['google_drive', 'Google Drive'],
    ['gmail', 'Gmail'], ['google_calendar', 'Google Calendar'],
    ['snowflake_brand', 'Snowflake'], ['python_brand', 'Python'], ['slack', 'Slack'],
    ['group', 'Users'], ['bar_chart', 'Chart'], ['email', 'Mail'], ['chats', 'Message'],
    ['sec_seal', 'Shield'], ['bolt', 'Lightning'],
  ].map(([value, label]) => ({ value, label, group: 'Built-in icons' })),
];
