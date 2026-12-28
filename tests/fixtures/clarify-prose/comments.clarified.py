def lane_state(lane):
    # The lane keeper parses the footer of the lane.
    # The lane keeper writes the state of the lane to the dashboard, so an operator can see which lane waits for a review.
    return footer_state(lane)
