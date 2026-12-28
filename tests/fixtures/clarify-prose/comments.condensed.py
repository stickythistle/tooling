
def lane_state(lane):
    # The footer of the lane is parsed by the lane keeper and the state of the lane is written to the dashboard, so an operator can see which lane waits for a review.
    return footer_state(lane)
