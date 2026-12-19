import { skillsDraft } from '../../src/lib/skills-draft';

export const skill = {
  name: 'Appointment scheduling',
  description: 'Checks overlapping calendar availability across time zones and updates the original invitation when a time changes.',
  tags: ['Scheduling', 'Calendar'],
  version: 'v4',
  information: [
    { label: 'Source', value: 'User' },
    { label: 'Status', value: 'Available' },
    { label: 'Scope', value: 'Tenant default' },
  ],
};

export const primaryPath = 'SKILL.md';

const playbook = `# Scheduling playbook

## Check availability

- Confirm the participants, duration, and time zone. Ask for any detail that is missing.
- Check the requested date or date range and offer up to three available times.
- Give the full date and time zone for each option so the recipient can compare them.

## Confirm the appointment

Wait for the requester to choose a time before booking it. Include the date, start and end time, location or call link, and anything the attendee should prepare.

## Handle changes

Check availability again when an appointment moves. Confirm the revised time with everyone affected and update the original invitation.
`;

const files = {
  'references/confirmation.md': `# Confirmation message

Hi Sam,

Your appointment is set for Tuesday, December 8, from 10:00 to 10:30 a.m. Eastern Time. Please check in at the front desk five minutes before the appointment.

Reply to this message if you need to reschedule.
`,
};

export const sampleSkillDraft = skillsDraft({ ...skill, body: playbook, files, required_tools: [] });
