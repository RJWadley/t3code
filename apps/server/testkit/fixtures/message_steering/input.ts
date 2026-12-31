import {
  MESSAGE_STEERING_INITIAL_PROMPT,
  MESSAGE_STEERING_STEER_PROMPT,
  type OrchestratorFixtureInput,
} from "../shared.ts";

export function messageSteeringInput(): OrchestratorFixtureInput {
  return {
    steps: [
      { type: "message", text: MESSAGE_STEERING_INITIAL_PROMPT },
      {
        type: "steer",
        text: MESSAGE_STEERING_STEER_PROMPT,
        targetRunIndex: 1,
      },
    ],
  };
}

/** The steer lands while the first answer is still streaming, so the provider holds its rest. */
const HELD_ANSWER_GATE_LABEL = "assistant.partial.rest";

export function messageSteeringDuringAnswerInput(): OrchestratorFixtureInput {
  return {
    steps: [
      { type: "message", text: MESSAGE_STEERING_INITIAL_PROMPT },
      { type: "steer", text: MESSAGE_STEERING_STEER_PROMPT, targetRunIndex: 1 },
      { type: "release_replay_gate", label: HELD_ANSWER_GATE_LABEL },
    ],
  };
}

export function messageRestartInput(): OrchestratorFixtureInput {
  return {
    steps: [
      { type: "message", text: MESSAGE_STEERING_INITIAL_PROMPT },
      {
        type: "restart",
        text: MESSAGE_STEERING_STEER_PROMPT,
        targetRunIndex: 1,
      },
    ],
  };
}
